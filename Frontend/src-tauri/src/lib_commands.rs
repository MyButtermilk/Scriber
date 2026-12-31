impl Drop for BackendManagerInner {
    fn drop(&mut self) {
        let state = lock_unpoisoned(&self.state);
        if self.shutdown_reason().is_some() || state.terminating.is_some() {
            // Explicit cleanup already owns this lifecycle.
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
async fn ensure_backend_running(
    app: AppHandle,
    retry_now: Option<bool>,
) -> Result<BackendStatus, String> {
    run_blocking_desktop_command("ensure_backend_running", move || {
        let manager = app.state::<BackendManager>();
        if retry_now == Some(true) {
            manager.ensure_started_now()
        } else {
            manager.ensure_started()
        }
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
fn hotkey_capture_renderer(window: WebviewWindow) -> Result<u64, String> {
    if window.label() != MAIN_WINDOW_LABEL || !window.is_visible().unwrap_or(false) {
        return Err("Shortcut recording requires the visible main window".into());
    }
    Ok(window.state::<DesktopHotkeyState>().capture_renderer())
}

#[tauri::command]
async fn set_global_hotkey_capture_active(
    window: WebviewWindow,
    owner: HotkeyCaptureOwner,
    active: bool,
) -> Result<DesktopHotkeyStatus, String> {
    if window.label() != MAIN_WINDOW_LABEL {
        return Err("Shortcut recording requires the main window".into());
    }
    let app = window.app_handle().clone();
    let hotkeys = app.state::<DesktopHotkeyState>();
    let Some(generation) = hotkeys.request_capture_transition(owner, active) else {
        return Ok(hotkeys.status());
    };
    run_blocking_desktop_command("set_global_hotkey_capture_active", move || {
        set_global_hotkey_capture_active_blocking(&app, active, generation)
    })
    .await?
}

fn set_global_hotkey_capture_active_blocking<R: Runtime>(
    app: &AppHandle<R>,
    active: bool,
    generation: u64,
) -> Result<DesktopHotkeyStatus, String> {
    let hotkey_state = app.state::<DesktopHotkeyState>();
    let _registration_guard = lock_unpoisoned(&hotkey_state.registration);
    // A close and the renderer's effect cleanup may both request release.
    // A late worker must never end capture in a reopened window.
    let apply = {
        let state = lock_unpoisoned(&hotkey_state.inner);
        state.capture_generation == generation && state.capture_suspended != active
    };
    if !apply {
        return Ok(hotkey_state.status());
    }
    if active {
        let manager = app.state::<BackendManager>();
        let session = lock_unpoisoned(&manager.state).session();
        if let Err(err) = unregister_global_shortcuts(app, &hotkey_state) {
            let message = format!("Could not suspend global hotkey capture: {err}");
            hotkey_state.set_capture_suspended(false, message.clone());
            manager.finish_hotkey_refresh(session, false);
            return Err(message);
        }
        let message = "Global hotkey suspended while recording a new shortcut".to_string();
        write_shell_log(&message);
        hotkey_state.set_capture_suspended(true, message);
        return Ok(hotkey_state.status());
    }

    hotkey_state.set_capture_suspended(
        false,
        "Global hotkey capture finished; refreshing registration".to_string(),
    );
    app.state::<BackendManager>().end_hotkey_pause();
    refresh_global_hotkey_for_app_locked(app, &hotkey_state)
}

fn release_hotkey_capture_of_hidden_window<R: Runtime>(app: &AppHandle<R>, label: &str) {
    retire_hotkey_capture(app, label, true);
}

fn release_hotkey_capture_of_destroyed_window<R: Runtime>(app: &AppHandle<R>, label: &str) {
    retire_hotkey_capture(app, label, false);
}

/// Never wait for the registration lock on the UI thread. The renderer
/// number also prevents a late hide event from closing a new dialog.
fn retire_hotkey_capture<R: Runtime>(app: &AppHandle<R>, label: &str, hidden: bool) {
    if label != MAIN_WINDOW_LABEL {
        return;
    }
    let (renderer, transition) = app.state::<DesktopHotkeyState>().retire_capture_renderer();
    if hidden {
        let _ = app.emit_to(
            MAIN_WINDOW_LABEL,
            "scriber-hotkey-capture-cancelled",
            renderer,
        );
    }
    let Some(generation) = transition else {
        return;
    };
    let app = app.clone();
    std::thread::spawn(move || {
        if let Err(error) = set_global_hotkey_capture_active_blocking(&app, false, generation) {
            write_shell_log(&format!(
                "global hotkey refresh after window close failed: {error}"
            ));
        }
    });
}

#[tauri::command]
fn initialize_desktop_window_frame(
    window: WebviewWindow,
) -> Result<Option<file_import::ImportNotice>, String> {
    if window.label() != MAIN_WINDOW_LABEL {
        return Err("main window required".to_string());
    }
    apply_desktop_window_frame(&window)?;
    reveal_initial_main_window(&window)?;
    Ok(window.state::<file_import::FileImportState>().take_notice())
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
    window: tauri::WebviewWindow,
    status: TrayUpdateStatusInput,
) -> Result<TrayStatus, String> {
    let owner = desktop_update::Owner::for_window(window.label())
        .ok_or("Unknown update window")?;
    let next = update_tray_status_for_app(&app, |state| {
        // A late cache or progress event must never acquire or release a gate.
        if !state.accepts_update_status(owner, status.installing) {
            return;
        }
        state.update_available = status.available;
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
    Ok(update_tray_status_for_app(&app, |state| {
        state.apply_recording_status(active, mode.as_deref());
    }))
}

fn tray_action_blocks_on_backend(action: &str) -> bool {
    TrayMicCommand::from_action(action).is_some() || action.trim() == "restart_backend"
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
