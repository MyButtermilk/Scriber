#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum TrayMicCommand {
    Start,
    Stop,
    Toggle,
}

impl TrayMicCommand {
    fn from_action(action: &str) -> Option<Self> {
        match action.trim() {
            "start_live" => Some(Self::Start),
            "stop_live" => Some(Self::Stop),
            // Retain the original command for clients that explicitly request a toggle.
            "toggle_live" => Some(Self::Toggle),
            _ => None,
        }
    }

    fn path(self) -> &'static str {
        match self {
            Self::Start => "/api/live-mic/start",
            Self::Stop => "/api/live-mic/stop-request",
            Self::Toggle => "/api/live-mic/toggle",
        }
    }

    fn send<R: Runtime>(self, app: &AppHandle<R>) -> Result<(), String> {
        // A tray click originates in Scriber. Never sample whichever window
        // happens to regain focus after the panel closes or the worker starts.
        self.send_with_body(app, None)
    }

    fn send_with_body<R: Runtime>(
        self,
        app: &AppHandle<R>,
        body: Option<&Value>,
    ) -> Result<(), String> {
        let manager = app.state::<BackendManager>();
        let backend_status = manager.ensure_started_now();
        if !backend_status.ready {
            return Err(format!(
                "backend is not ready for live recording: {}",
                backend_status.message
            ));
        }
        // Never reinterpret a displayed Stop as Start by reading the current
        // state again. Overlay and socket events own the resulting tray state;
        // the HTTP acknowledgement may arrive after a later transition.
        request_backend_json_with_body(&manager.access(), "POST", self.path(), body)?;
        Ok(())
    }
}

#[cfg(all(not(test), windows))]
pub(crate) fn stop_live_recording_from_shell<R: Runtime>(
    app: &AppHandle<R>,
    owner: Option<uuid::Uuid>,
    target: Option<dictation_target::DictationTarget>,
) -> Result<(), String> {
    let body = dictation_target::overlay_stop_body(owner, target);
    TrayMicCommand::Stop.send_with_body(app, body.as_ref())
}

impl TrayStatusInner {
    fn apply_overlay_status(&mut self, active: bool, mode: &str) {
        // Only a backend status can confirm a pending device release. The
        // overlay may already have hidden itself after its error timeout.
        if self.recording_mode != "cleanup" {
            self.recording_active = active;
            self.recording_mode = mode.to_string();
        }
    }

    fn apply_recording_status(&mut self, active: bool, mode: Option<&str>) {
        if let Some(phase) = mode.and_then(|m| m.strip_prefix("meeting-")) {
            self.meeting_state = match phase {
                "starting" => Some(TrayMeetingState::Starting),
                "recording" => Some(TrayMeetingState::Recording),
                "paused" => Some(TrayMeetingState::Paused),
                "stopping" | "finalizing" | "analyzing" => Some(TrayMeetingState::Processing),
                "idle" => None,
                _ => return,
            };
            return;
        }
        self.recording_active = active;
        self.recording_mode = normalize_tray_recording_mode(mode, active);
    }
}

fn normalize_tray_recording_mode(raw: Option<&str>, active: bool) -> String {
    let mode = raw.unwrap_or_default().trim().to_ascii_lowercase();
    match mode.as_str() {
        "initializing" | "recording" | "transcribing" | "idle" | "cleanup" | "hidden" => mode,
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
    let webview_hwnd = app
        .get_webview_window(MAIN_WINDOW_LABEL)
        .or_else(|| app.get_webview_window(TRAY_PANEL_LABEL))
        .and_then(|window| window.hwnd().ok())
        .map(|hwnd| hwnd.0 as windows_sys::Win32::Foundation::HWND);
    #[cfg(not(test))]
    let fallback_hwnd = win32_tray_panel::window_hwnd()
        .map(|raw| raw as windows_sys::Win32::Foundation::HWND);
    #[cfg(test)]
    let fallback_hwnd: Option<windows_sys::Win32::Foundation::HWND> = None;
    let owner = webview_hwnd
        .or(fallback_hwnd)
        .ok_or_else(|| "clipboard owner window unavailable".to_string())?;
    copy_text_to_clipboard_with_owner(owner, text)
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
        _ => false,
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
    if state.control.shutdown_reason().is_some() || state.terminating.is_some() {
        return status_from_state(state, false);
    }
    // Unexpected exits skip explicit termination. A fresh launch still
    // invalidates old probes, even if Windows reuses the same PID and port.
    state.advance_session();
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
            state.note_failed_start(Instant::now());
        }
    }
    // A freshly spawned backend is never immediately ready; readiness is confirmed on
    // the next supervisor tick, outside the lock, via health_ready().
    status_from_state(state, false)
}

fn managed_backend_start_timed_out(
    started_at: Option<Instant>,
    now: Instant,
    limit: Duration,
) -> bool {
    started_at
        .map(|started_at| now.duration_since(started_at) >= limit)
        .unwrap_or(false)
}

fn doubled(base: Duration, times: u32, maximum: Duration) -> Duration {
    base.saturating_mul(2u32.saturating_pow(times)).min(maximum)
}

/// A killed start loses its database work. Give the next one twice the time,
/// or a slow PC repeats the same work forever.
fn backend_start_limit(timed_out_starts: u32) -> Duration {
    let base = backend_start_timeout();
    doubled(base, timed_out_starts, BACKEND_START_TIMEOUT_MAX.max(base))
}

/// The first retry is immediate: the backend may only have lost its port.
fn backend_start_pause(failed_starts: u32) -> Duration {
    match failed_starts {
        0 | 1 => Duration::ZERO,
        failures => doubled(Duration::from_secs(1), failures - 2, SUPERVISOR_RETRY_MAX),
    }
}

fn hotkey_retry_interval(failures: u32) -> Duration {
    doubled(
        Duration::from_millis(500),
        failures.saturating_sub(1),
        SUPERVISOR_RETRY_MAX,
    )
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
    acquire_single_instance_guard_with_handoff(name, youtube_request, || {})
}

#[cfg(windows)]
fn acquire_single_instance_guard_with_handoff(
    name: &str,
    youtube_request: Option<&YoutubeDeepLinkRequest>,
    after_first_open: impl FnOnce(),
) -> Result<SingleInstanceGuard, String> {
    use windows_sys::Win32::{Foundation::WAIT_ABANDONED, System::Threading::ResetEvent};
    let started_at_ms = timestamp_millis();
    let wide_name = wide_null(name);
    let wide_show_event_name = wide_null(&format!("{name}.ShowMainWindow"));
    let wide_restart_name = wide_null(&format!("{name}.RestartPending"));
    unsafe {
        // Pin the restart signal first. If the predecessor exits between
        // opens, a mutex handle alone would keep the old mutex alive while
        // the signaled event disappeared with its last handle.
        let restart_event = CreateEventW(std::ptr::null(), 1, 0, wide_restart_name.as_ptr());
        if restart_event.is_null() {
            return Err("single-instance restart event creation failed".into());
        }
        after_first_open();
        let handle = CreateMutexW(std::ptr::null(), 1, wide_name.as_ptr());
        if handle.is_null() {
            let error = std::io::Error::last_os_error();
            let _ = CloseHandle(restart_event);
            return Err(format!("single-instance mutex creation failed: {error}"));
        }
        let existing = GetLastError() == ERROR_ALREADY_EXISTS;

        // A normal second launch still signals the existing window at once.
        // A restart successor must actually acquire the same mutex. A process
        // exit can release ownership as WAIT_ABANDONED instead of WAIT_OBJECT_0.
        let inherited = existing
            && WaitForSingleObject(restart_event, 0) == WAIT_OBJECT_0
            && matches!(
                WaitForSingleObject(handle, 5_000),
                WAIT_OBJECT_0 | WAIT_ABANDONED
            );
        if existing && !inherited {
            let _ = CloseHandle(restart_event);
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

        let _ = ResetEvent(restart_event);
        let show_event = CreateEventW(std::ptr::null(), 0, 0, wide_show_event_name.as_ptr());
        if show_event.is_null() {
            let error = std::io::Error::last_os_error();
            let _ = CloseHandle(restart_event);
            let _ = ReleaseMutex(handle);
            let _ = CloseHandle(handle);
            return Err(format!(
                "single-instance show event creation failed: {error}"
            ));
        }

        Ok(SingleInstanceGuard {
            handle,
            show_event,
            restart_event,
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

impl DesktopHotkeyState {
    fn new() -> Self {
        Self {
            registration: Mutex::new(()),
            #[cfg(windows)]
            remote: Mutex::new(None),
            inner: Mutex::new(DesktopHotkeyStateInner {
                registered_hotkey: None,
                remote_degraded: false,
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
                capture_requested: false,
                capture_owner: HotkeyCaptureOwner::default(),
                capture_generation: 0,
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
            message: if state.remote_degraded && state.registered_hotkey.is_some() {
                format!(
                    "{}; Remote Desktop does not support one or more local shortcuts",
                    state.message
                )
            } else {
                state.message.clone()
            },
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
        state.remote_degraded = false;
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
        state.clear_bindings();
        state.mode = mode;
        state.available = available;
        state.message = message;
    }

    fn is_capture_suspended(&self) -> bool {
        lock_unpoisoned(&self.inner).capture_suspended
    }

    fn capture_renderer(&self) -> u64 {
        lock_unpoisoned(&self.inner).capture_owner.renderer
    }

    /// Retire the renderer even if the asynchronous enable command has not
    /// started yet. A reopened document may restart its own dialog counter.
    fn retire_capture_renderer(&self) -> (u64, Option<u64>) {
        let mut state = lock_unpoisoned(&self.inner);
        let renderer = state.capture_owner.renderer;
        state.capture_owner = HotkeyCaptureOwner {
            renderer: renderer.wrapping_add(1),
            capture: 0,
        };
        (renderer, Self::queue_capture_transition(&mut state, false))
    }

    fn request_capture_transition(&self, owner: HotkeyCaptureOwner, active: bool) -> Option<u64> {
        let mut state = lock_unpoisoned(&self.inner);
        // A release can overtake its enable. Remember the completed dialog
        // even if no suspension was ever applied by the worker.
        if owner.renderer != state.capture_owner.renderer
            || owner.capture == 0
            || owner.capture < state.capture_owner.capture
            || (active && owner.capture == state.capture_owner.capture)
        {
            return None;
        }
        state.capture_owner = owner;
        Self::queue_capture_transition(&mut state, active)
    }

    fn queue_capture_transition(state: &mut DesktopHotkeyStateInner, active: bool) -> Option<u64> {
        if !active && !state.capture_requested && !state.capture_suspended {
            return None;
        }
        state.capture_requested = active;
        state.capture_generation = state.capture_generation.wrapping_add(1);
        Some(state.capture_generation)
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
            state.clear_bindings();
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
            let mut shortcuts = if enabled && status.registered && !status.capture_suspended {
                [status.hotkey, status.post_processing_hotkey]
                    .into_iter()
                    .filter(|s| !s.is_empty())
                    .collect::<Vec<_>>()
            } else {
                Vec::new()
            };
            // A locally valid shortcut can be outside the supported RDP
            // subset. Keep it local, and retain every supported binding.
            let configured = shortcuts.len();
            shortcuts.retain(|shortcut| remote_hotkey::supports(shortcut));
            lock_unpoisoned(&self.inner).remote_degraded = shortcuts.len() != configured;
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
                let monitor = remote_hotkey::Monitor::start(&shortcuts, move |id, pressed, target| {
                    handle_shortcut_id_event(
                        &app,
                        id,
                        if pressed {
                            ShortcutState::Pressed
                        } else {
                            ShortcutState::Released
                        },
                        || target,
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
                // In push-to-talk a new press after a release is a new dictation,
                // however soon it follows. A repeated press of a held key is
                // rejected below by the gesture that is still active.
                let new_push_to_talk_press = is_primary
                    && state.mode == "push_to_talk"
                    && state.push_to_talk_gesture.is_none();
                if !new_push_to_talk_press
                    && state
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

fn handle_shortcut_id_event<R: Runtime>(
    app: &AppHandle<R>,
    shortcut_id: u32,
    event_state: ShortcutState,
    capture_target: impl FnOnce() -> Option<dictation_target::DictationTarget>,
) {
    // Capture QPC at the actual Tauri callback boundary. The marker is inert
    // unless the explicit benchmark run-id environment contract was present
    // when this installed process started.
    let benchmark_callback_qpc = app
        .try_state::<BenchmarkHotkeyState>()
        .and_then(|state| state.callback_qpc_snapshot());
    // Count presses before admitting the gesture and through HTTP completion.
    let Ok(dispatch) = desktop_update::begin_shortcut(app, event_state) else {
        return;
    };
    let Some(action) = app
        .try_state::<DesktopHotkeyState>()
        .and_then(|state| state.action_for_event(shortcut_id, event_state, Instant::now()))
    else {
        return;
    };
    let path = action.path;
    // This includes an accepted push-to-talk release. Capture synchronously,
    // before the HTTP worker, without sampling unrelated key releases.
    let target = if path == MEETING_HOTKEY_BACKEND_PATH {
        None
    } else {
        capture_target()
    };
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

    let app_handle = app.clone();
    let action_id = Uuid::new_v4();
    let received_at = Instant::now();
    std::thread::spawn(move || {
        let _dispatch = dispatch;
        // Reveal/recreate the main WebView off the synchronous Windows shortcut
        // callback so close-to-tray recreation cannot deadlock the event loop.
        if let Some(workspace_path) = workspace_path_for_hotkey_action(path) {
            if let Err(err) = show_main_window_path(&app_handle, workspace_path) {
                write_shell_log(&format!(
                    "meeting hotkey could not reveal the workspace: {err}"
                ));
            }
        }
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
        // Explicit benchmark activations retain their own closed schema.
        let request_body = action
            .request_body(benchmark_body.or_else(|| dictation_target::gesture_body(path, target)));

        // Fast path: when the managed backend is already healthy and alive,
        // skip the synchronous GET /api/health roundtrip and post directly.
        // Only fall through to ensure_started()+retry on a pre-send connect
        // failure so a read timeout cannot dispatch a duplicate toggle.
        if let Some(fast_access) = manager.fast_ready_access() {
            match post_backend_path_with_body(&fast_access, path, request_body.as_ref()) {
                Ok(response) => {
                    if response.get("pushToTalkIgnored").and_then(Value::as_bool) == Some(true) {
                        hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
                    }
                    write_shell_log(&format!(
                        "hotkey_dispatch action_id={action_id} path={path} elapsed_ms={} outcome=completed",
                        received_at.elapsed().as_millis()
                    ));
                    return;
                }
                Err(err) if !err.starts_with("could not connect to backend:") => {
                    write_shell_log(&format!(
                        "global hotkey fast-path failed without retry action_id={action_id} path={path} elapsed_ms={}: {err}",
                        received_at.elapsed().as_millis()
                    ));
                    hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
                    return;
                }
                Err(_) => {}
            }
        }

        let mut status = manager.ensure_started_now();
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
    if policy.python.version != "3.15.3" || policy.python.cache_tag != "cpython-315" {
        return Err("Packaged Python runtime must be exactly CPython 3.15.3.".to_string());
    }
    let expected_tail = policy.runtime_flavor != "ClangPgo";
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
    if policy.python.dll.path != "_internal/python315.dll"
        || policy.python.dll.length == 0
        || !is_lower_sha256(&policy.python.dll.sha256)
        || !is_lower_sha256(&policy.runtime_lock_sha256)
    {
        return Err("Packaged Python runtime identity is invalid.".to_string());
    }
    let dll_path = spec.working_dir.join("_internal").join("python315.dll");
    let dll_length = fs::metadata(&dll_path)
        .map_err(|_| "Packaged python315.dll is missing.".to_string())?
        .len();
    if dll_length != policy.python.dll.length {
        return Err("Packaged python315.dll length does not match its policy.".to_string());
    }

    Ok(PythonRuntimeChildEnvironment {
        jit: if policy.jit.expected { "1" } else { "0" },
        manifest_path: Some(manifest_path),
        runtime_lock_sha256: Some(policy.runtime_lock_sha256),
    })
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
