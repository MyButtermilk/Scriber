fn spawn_audio_sidecar_process(
    program: &Path,
    path_hash: Option<String>,
) -> Result<ActiveAudioSidecar, AudioSidecarCallResult> {
    let mut process = Command::new(program);
    process
        .arg("--stdio")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    hide_child_console_window(&mut process);

    let mut child = process.spawn().map_err(|err| {
        unavailable_result(
            "audioSidecarSpawnFailed",
            format!("Rust audio sidecar spawn failed: {err}"),
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash.clone(),
            None,
        )
    })?;
    let pid = child.id();
    let Some(stdin) = child.stdin.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(unavailable_result(
            "audioSidecarPipeUnavailable",
            "Rust audio sidecar stdin was unavailable",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash.clone(),
            Some(pid),
        ));
    };
    let Some(stdout) = child.stdout.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(unavailable_result(
            "audioSidecarPipeUnavailable",
            "Rust audio sidecar stdout was unavailable",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash.clone(),
            Some(pid),
        ));
    };
    let (response_tx, response_rx) = mpsc::channel();
    thread::Builder::new()
        .name("scriber-audio-sidecar-stdout".to_string())
        .spawn(move || {
            let mut stdout = BufReader::new(stdout);
            let mut line = String::new();
            loop {
                line.clear();
                match read_json_line_limited(&mut stdout, &mut line) {
                    Ok(0) => {
                        let _ = response_tx.send(SidecarOutput::Eof);
                        break;
                    }
                    Ok(_) if line.trim().is_empty() => continue,
                    Ok(_) => {
                        if response_tx
                            .send(SidecarOutput::Line(std::mem::take(&mut line)))
                            .is_err()
                        {
                            break;
                        }
                    }
                    Err(err) => {
                        let _ = response_tx.send(SidecarOutput::ReadError(err.to_string()));
                        break;
                    }
                }
            }
        })
        .map_err(|err| {
            let _ = child.kill();
            let _ = child.wait();
            unavailable_result(
                "audioSidecarReaderSpawnFailed",
                format!("Rust audio sidecar stdout reader failed to start: {err}"),
                json!({
                    "sidecar": AUDIO_SIDECAR_NAME,
                    "sidecarExecutableAvailable": true,
                }),
                path_hash.clone(),
                Some(pid),
            )
        })?;
    Ok(ActiveAudioSidecar {
        child,
        stdin,
        response_rx,
        path_hash,
        pid,
        started_at: Instant::now(),
        capture_artifact_lease: None,
        prewarm_stop_pending: false,
    })
}

fn read_json_line_limited<R: BufRead>(reader: &mut R, line: &mut String) -> io::Result<usize> {
    line.clear();
    let bytes_read = reader
        .take((SIDECAR_JSON_LINE_MAX_BYTES + 1) as u64)
        .read_line(line)?;
    if bytes_read > SIDECAR_JSON_LINE_MAX_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "audio sidecar response line exceeded limit",
        ));
    }
    Ok(bytes_read)
}

fn sidecar_request(request_id: &str, command: &str, payload: Value) -> Value {
    json!({
        "protocolVersion": AUDIO_SIDECAR_PROTOCOL_VERSION,
        "requestId": request_id,
        "command": command,
        "payload": payload,
    })
}

fn shutdown_request() -> Value {
    sidecar_request(&Uuid::new_v4().simple().to_string(), "shutdown", json!({}))
}

fn write_sidecar_json_line(stdin: &mut impl Write, value: &Value) -> Result<(), String> {
    // Display writes a JSON value piecemeal. Assemble one packet before
    // touching the unbuffered child pipe, including for every status poll.
    let line = format!("{value}\n");
    stdin
        .write_all(line.as_bytes())
        .map_err(|err| format!("sidecar request write failed: {err}"))?;
    stdin
        .flush()
        .map_err(|err| format!("sidecar stdin flush failed: {err}"))
}

fn read_sidecar_response_line(
    response_rx: &Receiver<SidecarOutput>,
) -> Result<String, AudioSidecarCallResult> {
    read_sidecar_response_line_with_timeout(response_rx, SIDECAR_RESPONSE_TIMEOUT)
}

fn read_sidecar_response_line_with_timeout(
    response_rx: &Receiver<SidecarOutput>,
    timeout: Duration,
) -> Result<String, AudioSidecarCallResult> {
    match response_rx.recv_timeout(timeout) {
        Ok(SidecarOutput::Line(line)) => Ok(line),
        Ok(SidecarOutput::Eof) | Err(RecvTimeoutError::Disconnected) => Err(unavailable_result(
            "audioSidecarEmptyResponse",
            "Rust audio sidecar returned no response",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            None,
            None,
        )),
        Ok(SidecarOutput::ReadError(err)) => Err(unavailable_result(
            "audioSidecarReadFailed",
            format!("Rust audio sidecar read failed: {err}"),
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            None,
            None,
        )),
        Err(RecvTimeoutError::Timeout) => Err(unavailable_result(
            "audioSidecarResponseTimeout",
            "Rust audio sidecar response timed out",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
                "responseTimeoutMs": timeout.as_millis().min(u128::from(u64::MAX)) as u64,
            }),
            None,
            None,
        )),
    }
}

fn stop_sidecar_process(stream_id: &str, sidecar: &mut ActiveAudioSidecar, reason: &str) {
    stop_sidecar_process_with_command(stream_id, "streamId", "captureStop", sidecar, reason);
}

fn stop_prewarm_sidecar_process(prewarm_id: &str, sidecar: &mut ActiveAudioSidecar, reason: &str) {
    stop_sidecar_process_with_command(prewarm_id, "prewarmId", "prewarmStop", sidecar, reason);
}

fn stop_meeting_sidecar_process(
    meeting_capture_id: &str,
    sidecar: &mut ActiveAudioSidecar,
    reason: &str,
) {
    stop_sidecar_process_with_command(
        meeting_capture_id,
        "meetingCaptureId",
        "meetingCaptureStop",
        sidecar,
        reason,
    );
}

fn stop_sidecar_process_with_command(
    session_id: &str,
    id_key: &str,
    stop_command: &str,
    sidecar: &mut ActiveAudioSidecar,
    reason: &str,
) {
    if !session_id.is_empty() {
        let mut stop_payload = serde_json::Map::new();
        stop_payload.insert(id_key.to_string(), json!(session_id));
        stop_payload.insert("reason".to_string(), json!(reason));
        let _ = write_sidecar_json_line(
            &mut sidecar.stdin,
            &sidecar_request(
                &Uuid::new_v4().simple().to_string(),
                stop_command,
                Value::Object(stop_payload),
            ),
        );
    }
    let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
    let _ = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    if let Some(lease) = sidecar.capture_artifact_lease.take() {
        let _ = cleanup_or_retain_capture_artifact_lease(lease);
    }
}

fn with_process_identity(
    mut result: AudioSidecarCallResult,
    path_hash: Option<String>,
    pid: Option<u32>,
) -> AudioSidecarCallResult {
    result.executable_available = path_hash.is_some();
    result.executable_path_hash = path_hash;
    result.pid = pid;
    result
}

fn wait_for_sidecar_exit_or_kill(child: &mut Child, timeout: Duration) -> SidecarExitInfo {
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return SidecarExitInfo {
                    status: Some(status),
                    killed_after_timeout: false,
                    wait_error: None,
                };
            }
            Ok(None) => {
                if started.elapsed() >= timeout {
                    // A failed kill is not permission to wait indefinitely on
                    // a still-running producer, nor evidence that it exited.
                    let wait_result = child.kill().and_then(|()| child.wait());
                    return SidecarExitInfo {
                        status: wait_result.as_ref().ok().copied(),
                        killed_after_timeout: true,
                        wait_error: wait_result.err().map(|err| err.to_string()),
                    };
                }
                thread::sleep(SIDECAR_SHUTDOWN_POLL_INTERVAL.min(timeout));
            }
            Err(err) => {
                let wait_result = child.kill().and_then(|()| child.wait());
                return SidecarExitInfo {
                    status: wait_result.as_ref().ok().copied(),
                    killed_after_timeout: true,
                    wait_error: Some(match wait_result.err() {
                        Some(kill_err) => format!("{err}; termination failed: {kill_err}"),
                        None => err.to_string(),
                    }),
                };
            }
        }
    }
}

fn insert_sidecar_exit_info_fields(
    object: &mut serde_json::Map<String, Value>,
    exit: &SidecarExitInfo,
) {
    object.insert(
        "sidecarKilledAfterTimeout".to_string(),
        json!(exit.killed_after_timeout),
    );
    object.insert(
        "sidecarWaitError".to_string(),
        json!(exit.wait_error.as_deref()),
    );
}

fn with_exit_status(
    mut result: AudioSidecarCallResult,
    exit: &SidecarExitInfo,
) -> AudioSidecarCallResult {
    if let Some(object) = result.payload.as_object_mut() {
        object.insert(
            "exitStatus".to_string(),
            json!(exit.status.as_ref().and_then(|value| value.code())),
        );
        insert_sidecar_exit_info_fields(object, exit);
    }
    result
}

#[cfg(windows)]
fn cleanup_stray_audio_sidecar_processes_for(program: Option<&Path>, _reason: &str) -> usize {
    let Some(program) = program else {
        return 0;
    };
    let target_path = normalized_process_path(program);
    if target_path.is_empty() {
        return 0;
    }

    let current_pid = unsafe { GetCurrentProcessId() };
    let mut stopped = 0usize;
    for pid in matching_audio_sidecar_process_ids(&target_path) {
        if pid == current_pid {
            continue;
        }
        if terminate_process_by_id(pid) {
            stopped = stopped.saturating_add(1);
        }
    }
    stopped
}

#[cfg(not(windows))]
fn cleanup_stray_audio_sidecar_processes_for(_program: Option<&Path>, _reason: &str) -> usize {
    0
}

#[cfg(windows)]
fn matching_audio_sidecar_process_ids(target_path: &str) -> Vec<u32> {
    let snapshot = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    if snapshot == INVALID_HANDLE_VALUE {
        return Vec::new();
    }

    let mut pids = Vec::new();
    let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
    entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
    let mut has_entry = unsafe { Process32FirstW(snapshot, &mut entry) } != 0;
    while has_entry {
        let exe_name = wide_process_name(&entry.szExeFile);
        if audio_sidecar_executable_names()
            .iter()
            .any(|allowed| exe_name.eq_ignore_ascii_case(allowed))
        {
            if let Some(path) = process_image_path(entry.th32ProcessID) {
                if normalized_process_path(&path) == target_path {
                    pids.push(entry.th32ProcessID);
                }
            }
        }
        has_entry = unsafe { Process32NextW(snapshot, &mut entry) } != 0;
    }
    unsafe {
        let _ = CloseHandle(snapshot);
    }
    pids
}

#[cfg(windows)]
fn process_image_path(pid: u32) -> Option<PathBuf> {
    let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if handle.is_null() {
        return None;
    }
    let mut buffer = vec![0u16; 32_768];
    let mut size = buffer.len() as u32;
    let ok = unsafe { QueryFullProcessImageNameW(handle, 0, buffer.as_mut_ptr(), &mut size) };
    unsafe {
        let _ = CloseHandle(handle);
    }
    if ok == 0 || size == 0 {
        return None;
    }
    buffer.truncate(size as usize);
    Some(PathBuf::from(String::from_utf16_lossy(&buffer)))
}

#[cfg(windows)]
fn terminate_process_by_id(pid: u32) -> bool {
    let handle = unsafe { OpenProcess(PROCESS_TERMINATE, 0, pid) };
    if handle.is_null() {
        return false;
    }
    let terminated = unsafe { TerminateProcess(handle, 0) } != 0;
    unsafe {
        let _ = CloseHandle(handle);
    }
    terminated
}

#[cfg(windows)]
fn normalized_process_path(path: &Path) -> String {
    path.canonicalize()
        .unwrap_or_else(|_| path.to_path_buf())
        .to_string_lossy()
        .replace('/', "\\")
        .trim()
        .to_ascii_lowercase()
}

#[cfg(windows)]
fn wide_process_name(raw: &[u16]) -> String {
    let len = raw
        .iter()
        .position(|value| *value == 0)
        .unwrap_or(raw.len());
    String::from_utf16_lossy(&raw[..len])
}

fn parse_sidecar_response(
    raw: &str,
    expected_request_id: &str,
    path_hash: Option<String>,
    pid: Option<u32>,
) -> AudioSidecarCallResult {
    let parsed = match serde_json::from_str::<Value>(raw) {
        Ok(Value::Object(map)) => Value::Object(map),
        Ok(_) => {
            return unavailable_result(
                "audioSidecarInvalidResponse",
                "Rust audio sidecar response was not an object",
                json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
                path_hash,
                pid,
            )
        }
        Err(err) => {
            return unavailable_result(
                "audioSidecarInvalidJson",
                format!("Rust audio sidecar returned invalid JSON: {err}"),
                json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
                path_hash,
                pid,
            )
        }
    };

    if parsed.get("protocolVersion").and_then(Value::as_str) != Some(AUDIO_SIDECAR_PROTOCOL_VERSION)
    {
        return unavailable_result(
            "audioSidecarProtocolMismatch",
            "Rust audio sidecar protocolVersion mismatch",
            json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
            path_hash,
            pid,
        );
    }
    if parsed.get("requestId").and_then(Value::as_str) != Some(expected_request_id) {
        return unavailable_result(
            "audioSidecarRequestMismatch",
            "Rust audio sidecar requestId mismatch",
            json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
            path_hash,
            pid,
        );
    }
    let success = parsed
        .get("success")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    AudioSidecarCallResult {
        success,
        error_code: parsed
            .get("errorCode")
            .and_then(Value::as_str)
            .map(str::to_string),
        fallback_reason: parsed
            .get("fallbackReason")
            .and_then(Value::as_str)
            .map(str::to_string),
        payload: parsed.get("payload").cloned().unwrap_or_else(|| json!({})),
        executable_available: true,
        executable_path_hash: path_hash,
        pid,
    }
}

fn unavailable_result(
    code: impl Into<String>,
    reason: impl Into<String>,
    payload: Value,
    executable_path_hash: Option<String>,
    pid: Option<u32>,
) -> AudioSidecarCallResult {
    AudioSidecarCallResult {
        success: false,
        error_code: Some(code.into()),
        fallback_reason: Some(reason.into()),
        payload,
        executable_available: executable_path_hash.is_some(),
        executable_path_hash,
        pid,
    }
}

fn find_audio_sidecar_executable() -> Option<PathBuf> {
    if let Ok(raw) = env::var(AUDIO_SIDECAR_EXE_ENV) {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let path = PathBuf::from(trimmed);
            if is_allowed_audio_sidecar_executable_name(&path) && path.is_file() {
                return Some(path);
            }
        }
    }
    find_audio_sidecar_executable_in_dirs(
        &audio_sidecar_executable_dirs(),
        audio_sidecar_executable_names(),
    )
}

fn audio_sidecar_executable_dirs() -> Vec<PathBuf> {
    let exe_parent = env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf));
    let current_dir = env::current_dir().ok();
    audio_sidecar_executable_dirs_for(exe_parent.as_deref(), current_dir.as_deref())
}

fn audio_sidecar_executable_dirs_for(
    exe_parent: Option<&Path>,
    current_dir: Option<&Path>,
) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    if let Some(parent) = exe_parent {
        push_unique_dir(&mut dirs, parent.to_path_buf());
        push_unique_dir(&mut dirs, parent.join("audio-sidecar"));
        push_unique_dir(&mut dirs, parent.join("resources").join("audio-sidecar"));
        push_unique_dir(&mut dirs, parent.join("resources"));
    }
    if let Some(current_dir) = current_dir {
        push_unique_dir(&mut dirs, current_dir.to_path_buf());
        push_unique_dir(&mut dirs, current_dir.join("audio-sidecar"));
        push_unique_dir(
            &mut dirs,
            current_dir.join("resources").join("audio-sidecar"),
        );
    }
    dirs
}

fn find_audio_sidecar_executable_in_dirs(dirs: &[PathBuf], names: &[&str]) -> Option<PathBuf> {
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

fn is_allowed_audio_sidecar_executable_name(path: &Path) -> bool {
    let Some(file_name) = path.file_name().and_then(|name| name.to_str()) else {
        return false;
    };
    audio_sidecar_executable_names()
        .iter()
        .any(|allowed| file_name.eq_ignore_ascii_case(allowed))
}

#[cfg(windows)]
fn audio_sidecar_executable_names() -> &'static [&'static str] {
    &[
        "scriber-audio-sidecar.exe",
        "scriber-audio-sidecar-x86_64-pc-windows-msvc.exe",
    ]
}

#[cfg(not(windows))]
fn audio_sidecar_executable_names() -> &'static [&'static str] {
    &[
        "scriber-audio-sidecar",
        "scriber-audio-sidecar-x86_64-unknown-linux-gnu",
        "scriber-audio-sidecar-aarch64-apple-darwin",
        "scriber-audio-sidecar-x86_64-apple-darwin",
    ]
}

fn push_unique_dir(dirs: &mut Vec<PathBuf>, dir: PathBuf) {
    if !dirs.iter().any(|existing| existing == &dir) {
        dirs.push(dir);
    }
}

fn hash_sensitive_identifier(raw: &str) -> String {
    let mut hash = 0xcbf29ce484222325u64;
    for byte in raw.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{hash:016x}")
}

#[cfg(windows)]
fn hide_child_console_window(command: &mut Command) {
    command.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(windows))]
fn hide_child_console_window(_command: &mut Command) {}
