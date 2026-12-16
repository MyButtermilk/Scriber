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

fn can_start_live_mic(path: &str) -> bool {
    matches!(
        path,
        "/api/live-mic/start"
            | "/api/live-mic/start-post-processing"
            | "/api/live-mic/toggle"
            | "/api/live-mic/toggle-post-processing"
    )
}

fn should_attach_benchmark_hotkey_marker(path: &str, recording_active: bool) -> bool {
    !recording_active && can_start_live_mic(path)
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
    let _ = stream.set_nodelay(true);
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

fn backend_read_timeout(method: &str, path: &str) -> Duration {
    // Cold starts await the six-second prewarm request and load the pipeline
    // runtime before replying. Never retry a toggle after a read timeout.
    if method == "POST" && can_start_live_mic(path) {
        Duration::from_secs(10)
    } else {
        Duration::from_secs(5)
    }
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
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(backend_read_timeout(method, path)));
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
    let _ = stream.set_nodelay(true);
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
    let _ = stream.set_nodelay(true);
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
