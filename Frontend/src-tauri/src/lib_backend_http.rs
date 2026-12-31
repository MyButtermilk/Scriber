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
            if let Err(err) = refresh_pending_hotkey(&app, status.ready) {
                if last_hotkey_refresh_error.as_deref() != Some(err.as_str()) {
                    write_shell_log(&format!(
                        "global hotkey registration after backend ready failed; will retry: {err}"
                    ));
                    last_hotkey_refresh_error = Some(err);
                }
            } else {
                last_hotkey_refresh_error = None;
            }
            if status.ready && !tray_refreshed_after_ready {
                refresh_tray_menu_for_app(&app, "backend ready");
                tray_refreshed_after_ready = true;
            } else if !status.ready {
                tray_refreshed_after_ready = false;
            }
            let sleep_interval = if !status.ready {
                not_ready_ticks = not_ready_ticks.saturating_add(1);
                // Cover a slow start after a cold boot at full rate: the global
                // hotkey is registered on the first ready tick.
                if not_ready_ticks <= 100 {
                    Duration::from_millis(50)
                } else {
                    Duration::from_millis(250)
                }
            } else if manager.hotkey_refresh_pending() || !tray_refreshed_after_ready {
                not_ready_ticks = 0;
                manager.hotkey_retry_interval()
            } else {
                not_ready_ticks = 0;
                BACKEND_SUPERVISOR_IDLE_INTERVAL
            };
            if !manager.wait_for_supervisor_tick(sleep_interval) {
                break;
            }
        }
    });
}

fn start_native_device_event_monitor(
    manager: &BackendManager,
) -> Option<audio_devices::NativeDeviceEventMonitorHandle> {
    let raw_mode = env::var("SCRIBER_NATIVE_DEVICE_EVENTS").ok();
    let mode = audio_devices::native_device_events_mode_from_env(raw_mode.as_deref());
    let post_hints = mode == audio_devices::NativeDeviceEventsMode::Enabled;
    let backend_access = manager.weak_access();
    let mut observe_only_log_state = NativeDeviceObserveOnlyLogState::default();
    let on_event = move |event: audio_devices::NativeDeviceEvent| {
        if !post_hints {
            if let Some(message) = observe_only_log_state.maybe_summary(&event, Instant::now()) {
                write_shell_log(&message);
            }
            return;
        }

        let Some(access) = backend_access() else {
            return;
        };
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

fn refresh_pending_hotkey<R: Runtime>(app: &AppHandle<R>, ready: bool) -> Result<(), String> {
    let manager = app.state::<BackendManager>();
    if !ready || !manager.hotkey_refresh_pending() {
        return Ok(());
    }
    let hotkey_state = app.state::<DesktopHotkeyState>();
    let _registration_guard = lock_unpoisoned(&hotkey_state.registration);
    // An explicit refresh may already have succeeded while we waited. Never
    // rebuild a working (even partially registered) set of shortcuts then.
    if manager.hotkey_refresh_pending() {
        refresh_global_hotkey_for_app_locked(app, &hotkey_state)?;
    }
    Ok(())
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

fn parse_global_shortcut(hotkey: &str) -> Result<Shortcut, String> {
    let shortcut = hotkey
        .parse::<Shortcut>()
        .map_err(|_| "Invalid global shortcut".to_string())?;
    // global-hotkey 0.8 maps this key to VK_E on Windows.
    if shortcut.key == tauri_plugin_global_shortcut::Code::NumpadEqual {
        return Err("Unsupported global shortcut key".into());
    }
    Ok(shortcut)
}

fn shortcut_id_for_hotkey(hotkey: &str) -> Option<u32> {
    parse_global_shortcut(hotkey)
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
        .map(|part| {
            let key = part.to_ascii_lowercase();
            match key.as_str() {
                "win" | "windows" | "meta" => "super".to_owned(),
                _ => key,
            }
        })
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

const BACKEND_HTTP_POOL_MAX_CONNECTIONS: usize = 8;

struct PooledBackendConnection {
    port: u16,
    stream: TcpStream,
}

static BACKEND_HTTP_POOL: Mutex<Vec<PooledBackendConnection>> = Mutex::new(Vec::new());

struct ParsedBackendHttpResponse {
    status: String,
    body: String,
    keep_alive: bool,
}

#[derive(Debug)]
enum PooledResponseError {
    StaleConnection(String),
    Fatal(String),
}

fn take_pooled_backend_stream(port: u16) -> Option<TcpStream> {
    let mut pool = BACKEND_HTTP_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let index = pool.iter().rposition(|entry| entry.port == port)?;
    Some(pool.swap_remove(index).stream)
}

fn return_pooled_backend_stream(port: u16, stream: TcpStream) {
    let mut pool = BACKEND_HTTP_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if pool.len() >= BACKEND_HTTP_POOL_MAX_CONNECTIONS {
        pool.remove(0);
    }
    pool.push(PooledBackendConnection { port, stream });
}

fn clear_pooled_backend_streams(port: u16) {
    let mut pool = BACKEND_HTTP_POOL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    pool.retain(|entry| entry.port != port);
}

fn is_retryable_idle_socket_error(err: &std::io::Error) -> bool {
    matches!(
        err.kind(),
        std::io::ErrorKind::BrokenPipe
            | std::io::ErrorKind::ConnectionReset
            | std::io::ErrorKind::ConnectionAborted
            | std::io::ErrorKind::NotConnected
            | std::io::ErrorKind::UnexpectedEof
    )
}

fn configure_backend_stream(stream: &TcpStream, read_timeout: Duration, write_timeout: Duration) {
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(read_timeout));
    let _ = stream.set_write_timeout(Some(write_timeout));
}

fn connect_backend_stream(
    addr: &SocketAddr,
    read_timeout: Duration,
    write_timeout: Duration,
) -> Result<TcpStream, String> {
    let stream = TcpStream::connect_timeout(addr, Duration::from_millis(500))
        .map_err(|err| format!("could not connect to backend: {err}"))?;
    configure_backend_stream(&stream, read_timeout, write_timeout);
    Ok(stream)
}

struct ShutdownResponseReader {
    stream: TcpStream,
    deadline: Instant,
}

impl Read for ShutdownResponseReader {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let remaining = self.deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        self.stream.set_read_timeout(Some(remaining))?;
        self.stream.read(buf)
    }
}

#[derive(Debug, PartialEq, Eq)]
enum ShutdownAck {
    Confirmed,
    Unconfirmed,
}

fn request_backend_shutdown(
    access: &BackendAccess,
    mut child_is_running: impl FnMut() -> bool,
    owns_endpoint: impl FnOnce(&TcpStream) -> bool,
) -> Result<ShutdownAck, String> {
    let (host, port) = parse_loopback_backend_url(&access.base_url)
        .map_err(|_| "invalid managed shutdown endpoint")?;
    if access.session_token.trim().is_empty() || access.session_token.contains(['\r', '\n']) {
        return Err("invalid managed shutdown credentials".into());
    }
    clear_pooled_backend_streams(port);
    if !child_is_running() {
        return Err("managed backend is no longer running".into());
    }
    let addr = SocketAddr::from((host, port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(500))
        .map_err(|_| "could not connect for backend shutdown")?;
    let _ = stream.set_nodelay(true);
    stream
        .set_write_timeout(Some(Duration::from_secs(1)))
        .map_err(|_| "could not set backend shutdown deadline")?;
    // The listener can change even while the old process is still alive.
    // Check this exact connection and then the original process handle,
    // before constructing or sending a request containing credentials.
    if !owns_endpoint(&stream) || !child_is_running() {
        return Err("managed shutdown endpoint ownership could not be verified".into());
    }
    let request = build_backend_http_request(
        "POST",
        "/api/runtime/shutdown",
        port,
        &access.session_token,
        "",
    );
    stream
        .write_all(request.as_bytes())
        .map_err(|_| "could not write backend shutdown request")?;
    // A complete response acknowledges the request even if Python is still
    // draining work and has not yet closed the socket. Never retry this POST.
    let mut reader = ShutdownResponseReader {
        stream,
        deadline: Instant::now() + Duration::from_secs(1),
    };
    // EOF, a truncated reply or a timeout after write_all cannot disprove
    // admission. Preserve the same bounded grace period, without a second POST.
    let code = read_backend_http_response(&mut reader, BACKEND_HEALTH_MAX_RESPONSE_BYTES)
        .ok()
        .and_then(|response| {
            let mut parts = response.status.split_ascii_whitespace();
            if !matches!(parts.next(), Some("HTTP/1.0" | "HTTP/1.1")) {
                return None;
            }
            parts.next()?.parse::<u16>().ok()
        });
    match code {
        Some(200..=299) => Ok(ShutdownAck::Confirmed),
        Some(code @ 400..=499) => Err(format!("backend shutdown returned HTTP {code}")),
        _ => Ok(ShutdownAck::Unconfirmed),
    }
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
    let read_timeout = backend_read_timeout(method, path);
    let write_timeout = Duration::from_secs(2);
    let body_text = body.map(Value::to_string).unwrap_or_default();
    // EOF before the first response byte can also mean the backend applied a
    // command and lost its reply. Repeating a stop toggle would start a new
    // recording. Only a bodyless read may borrow or replace an idle socket.
    let pooled_read = method == "GET" && body.is_none();
    let request = build_backend_http_request_with_connection(
        method,
        path,
        port,
        &access.session_token,
        &body_text,
        if pooled_read { "keep-alive" } else { "close" },
    );

    let mut pooled_stream = if pooled_read {
        take_pooled_backend_stream(port)
    } else {
        None
    };
    // Taking the cached stream consumes the only retry opportunity. A
    // failure on a fresh socket is final, even on a partial write.
    loop {
        let (mut stream, reused) = if let Some(stream) = pooled_stream.take() {
            configure_backend_stream(&stream, read_timeout, write_timeout);
            (stream, true)
        } else {
            (
                connect_backend_stream(&addr, read_timeout, write_timeout)?,
                false,
            )
        };

        if let Err(err) = stream.write_all(request.as_bytes()) {
            if reused && is_retryable_idle_socket_error(&err) {
                continue;
            }
            return Err(format!("could not write backend request: {err}"));
        }

        let response =
            match read_backend_http_response(&mut stream, BACKEND_JSON_MAX_RESPONSE_BYTES) {
                Ok(response) => response,
                Err(PooledResponseError::StaleConnection(_)) if reused => {
                    continue;
                }
                Err(
                    PooledResponseError::StaleConnection(message)
                    | PooledResponseError::Fatal(message),
                ) => {
                    return Err(message);
                }
            };

        if pooled_read && response.keep_alive {
            return_pooled_backend_stream(port, stream);
        }

        if !response.status.starts_with("HTTP/1.1 2") && !response.status.starts_with("HTTP/1.0 2")
        {
            return Err(format!("backend returned {}", response.status));
        }
        return serde_json::from_str::<Value>(&response.body)
            .map_err(|err| format!("backend returned invalid JSON: {err}"));
    }
}

fn find_bytes_subsequence(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn read_more_response_bytes<R: Read>(
    reader: &mut R,
    buf: &mut Vec<u8>,
    total_read: &mut u64,
    limit: u64,
) -> Result<usize, PooledResponseError> {
    let mut chunk = [0u8; 4096];
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => return Ok(0),
            Ok(read) => {
                *total_read = total_read.saturating_add(read as u64);
                if *total_read > limit {
                    return Err(PooledResponseError::Fatal(format!(
                        "backend response exceeded {limit} bytes"
                    )));
                }
                buf.extend_from_slice(&chunk[..read]);
                return Ok(read);
            }
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(err) => {
                let message = format!("could not read backend response: {err}");
                if *total_read == 0 && is_retryable_idle_socket_error(&err) {
                    return Err(PooledResponseError::StaleConnection(message));
                }
                return Err(PooledResponseError::Fatal(message));
            }
        }
    }
}

fn read_chunked_http_body<R: Read>(
    reader: &mut R,
    buf: &mut Vec<u8>,
    body_start: usize,
    total_read: &mut u64,
    limit: u64,
) -> Result<(String, bool), PooledResponseError> {
    let mut cursor = body_start;
    let mut decoded = Vec::new();
    loop {
        let line_rel = loop {
            if let Some(pos) = find_bytes_subsequence(&buf[cursor..], b"\r\n") {
                break pos;
            }
            let read = read_more_response_bytes(reader, buf, total_read, limit)?;
            if read == 0 {
                return Err(PooledResponseError::Fatal(
                    "backend closed connection during chunked response".to_string(),
                ));
            }
        };
        let line_bytes = &buf[cursor..cursor + line_rel];
        let line_str = std::str::from_utf8(line_bytes).map_err(|_| {
            PooledResponseError::Fatal("backend returned non-UTF-8 chunk size".to_string())
        })?;
        let size_hex = line_str.split(';').next().unwrap_or_default().trim();
        let chunk_size = usize::from_str_radix(size_hex, 16).map_err(|_| {
            PooledResponseError::Fatal("backend returned malformed chunk size".to_string())
        })?;
        cursor += line_rel + 2;

        if chunk_size == 0 {
            loop {
                let trailer_rel = loop {
                    if let Some(pos) = find_bytes_subsequence(&buf[cursor..], b"\r\n") {
                        break pos;
                    }
                    let read = read_more_response_bytes(reader, buf, total_read, limit)?;
                    if read == 0 {
                        return Err(PooledResponseError::Fatal(
                            "backend closed connection before chunked trailer end".to_string(),
                        ));
                    }
                };
                cursor += trailer_rel + 2;
                if trailer_rel == 0 {
                    break;
                }
            }
            let body = String::from_utf8(decoded).map_err(|err| {
                PooledResponseError::Fatal(format!("backend response was not valid UTF-8: {err}"))
            })?;
            return Ok((body, cursor == buf.len()));
        }

        let needed = cursor
            .checked_add(chunk_size)
            .and_then(|end| end.checked_add(2))
            .ok_or_else(|| {
                PooledResponseError::Fatal(format!("backend response exceeded {limit} bytes"))
            })?;
        if (needed as u64) > limit {
            return Err(PooledResponseError::Fatal(format!(
                "backend response exceeded {limit} bytes"
            )));
        }
        while buf.len() < needed {
            let read = read_more_response_bytes(reader, buf, total_read, limit)?;
            if read == 0 {
                return Err(PooledResponseError::Fatal(
                    "backend closed connection before chunk data completed".to_string(),
                ));
            }
        }
        if &buf[cursor + chunk_size..cursor + chunk_size + 2] != b"\r\n" {
            return Err(PooledResponseError::Fatal(
                "backend returned malformed chunk terminator".to_string(),
            ));
        }
        decoded.extend_from_slice(&buf[cursor..cursor + chunk_size]);
        cursor += chunk_size + 2;
    }
}

fn read_backend_http_response<R: Read>(
    reader: &mut R,
    max_response_bytes: u64,
) -> Result<ParsedBackendHttpResponse, PooledResponseError> {
    let limit = max_response_bytes.max(1);
    let mut buf = Vec::new();
    let mut total_read: u64 = 0;

    let header_end = loop {
        if let Some(pos) = find_bytes_subsequence(&buf, b"\r\n\r\n") {
            break pos;
        }
        let read = read_more_response_bytes(reader, &mut buf, &mut total_read, limit)?;
        if read == 0 {
            if total_read == 0 {
                return Err(PooledResponseError::StaleConnection(
                    "backend closed connection before response".to_string(),
                ));
            }
            return Err(PooledResponseError::Fatal(
                "backend returned malformed HTTP response".to_string(),
            ));
        }
    };

    let head = std::str::from_utf8(&buf[..header_end]).map_err(|err| {
        PooledResponseError::Fatal(format!(
            "backend response headers were not valid UTF-8: {err}"
        ))
    })?;
    let status = head.lines().next().unwrap_or_default().to_string();
    let is_http_11 = status.starts_with("HTTP/1.1 ");
    let is_http_10 = status.starts_with("HTTP/1.0 ");

    let mut content_length: Option<u64> = None;
    let mut is_chunked = false;
    let mut connection_close = false;
    let mut connection_keep_alive = false;

    for line in head.lines().skip(1) {
        let Some((name, value)) = line.split_once(':') else {
            continue;
        };
        let lower_name = name.trim().to_ascii_lowercase();
        let trimmed_value = value.trim();
        match lower_name.as_str() {
            "content-length" => {
                let parsed = trimmed_value.parse::<u64>().map_err(|_| {
                    PooledResponseError::Fatal(
                        "backend returned invalid Content-Length header".to_string(),
                    )
                })?;
                if let Some(existing) = content_length {
                    if existing != parsed {
                        return Err(PooledResponseError::Fatal(
                            "backend returned conflicting Content-Length headers".to_string(),
                        ));
                    }
                } else {
                    content_length = Some(parsed);
                }
            }
            "transfer-encoding" => {
                if trimmed_value
                    .split(',')
                    .any(|token| token.trim().eq_ignore_ascii_case("chunked"))
                {
                    is_chunked = true;
                }
            }
            "connection" => {
                for token in trimmed_value.split(',') {
                    let trimmed = token.trim();
                    if trimmed.eq_ignore_ascii_case("close") {
                        connection_close = true;
                    } else if trimmed.eq_ignore_ascii_case("keep-alive") {
                        connection_keep_alive = true;
                    }
                }
            }
            _ => {}
        }
    }

    let keep_alive_by_headers = if connection_close {
        false
    } else if is_http_11 {
        true
    } else if is_http_10 {
        connection_keep_alive
    } else {
        false
    };

    let body_start = header_end + 4;
    if is_chunked {
        let (body, clean_boundary) =
            read_chunked_http_body(reader, &mut buf, body_start, &mut total_read, limit)?;
        return Ok(ParsedBackendHttpResponse {
            status,
            body,
            keep_alive: keep_alive_by_headers && clean_boundary,
        });
    }

    if let Some(content_len) = content_length {
        let required_u64 = (body_start as u64).saturating_add(content_len);
        if required_u64 > limit {
            return Err(PooledResponseError::Fatal(format!(
                "backend response exceeded {limit} bytes"
            )));
        }
        let required_len = usize::try_from(required_u64).map_err(|_| {
            PooledResponseError::Fatal(format!("backend response exceeded {limit} bytes"))
        })?;
        while buf.len() < required_len {
            let read = read_more_response_bytes(reader, &mut buf, &mut total_read, limit)?;
            if read == 0 {
                return Err(PooledResponseError::Fatal(
                    "backend closed connection before full response body".to_string(),
                ));
            }
        }
        let body = std::str::from_utf8(&buf[body_start..required_len])
            .map_err(|err| {
                PooledResponseError::Fatal(format!("backend response was not valid UTF-8: {err}"))
            })?
            .to_string();
        return Ok(ParsedBackendHttpResponse {
            status,
            body,
            keep_alive: keep_alive_by_headers && buf.len() == required_len,
        });
    }

    // Without Content-Length or chunked framing, read until EOF and never reuse the socket.
    while read_more_response_bytes(reader, &mut buf, &mut total_read, limit)? > 0 {}
    let body = std::str::from_utf8(&buf[body_start..])
        .map_err(|err| {
            PooledResponseError::Fatal(format!("backend response was not valid UTF-8: {err}"))
        })?
        .to_string();
    Ok(ParsedBackendHttpResponse {
        status,
        body,
        keep_alive: false,
    })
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
    build_backend_http_request_with_connection(method, path, port, session_token, body, "close")
}

fn build_backend_http_request_with_connection(
    method: &str,
    path: &str,
    port: u16,
    session_token: &str,
    body: &str,
    connection: &str,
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
        "{method} {path} HTTP/1.1\r\nHost: {DEFAULT_HOST}:{port}\r\n{token_header}{content_type_header}Content-Length: {}\r\nConnection: {connection}\r\n\r\n{body}",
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

const STARTING_BACKEND_CONNECT_TIMEOUT: Duration = Duration::from_millis(50);

fn health_ready(port: u16) -> bool {
    health_ready_within(port, Duration::from_millis(250))
}

fn health_ready_within(port: u16, connect_timeout: Duration) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, connect_timeout) else {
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
