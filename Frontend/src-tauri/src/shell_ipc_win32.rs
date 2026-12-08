#[cfg(windows)]
fn schedule_clipboard_restore(
    previous_clipboard: ClipboardSnapshot,
    options: ClipboardOptions,
    expected_sequence: u32,
    restore_delay_ms: u64,
) {
    thread::spawn(move || {
        if restore_delay_ms > 0 {
            thread::sleep(Duration::from_millis(restore_delay_ms));
        }
        let _ = restore_clipboard_now(Some(&previous_clipboard), expected_sequence, &options);
    });
}

#[cfg(windows)]
fn restore_clipboard_now(
    previous_clipboard: Option<&ClipboardSnapshot>,
    expected_sequence: u32,
    options: &ClipboardOptions,
) -> Value {
    let Some(previous_clipboard) = previous_clipboard else {
        return json!({
            "scheduled": false,
            "attempted": false,
            "succeeded": Value::Null,
            "skippedReason": "previousClipboardUnavailable",
            "errorCode": Value::Null,
        });
    };

    let current_sequence = clipboard_sequence_number();
    if !clipboard_sequence_is_unchanged(expected_sequence, current_sequence) {
        let skipped_reason = if expected_sequence == 0 || current_sequence == 0 {
            "clipboardSequenceUnavailable"
        } else {
            "clipboardSequenceChanged"
        };
        let mut status = json!({
            "scheduled": false,
            "attempted": false,
            "succeeded": Value::Null,
            "skippedReason": skipped_reason,
            "errorCode": Value::Null,
        });
        if let Some(object) = status.as_object_mut() {
            if let Some(summary) = previous_clipboard.summary().as_object() {
                for (key, value) in summary {
                    object.insert(key.clone(), value.clone());
                }
            }
        }
        return status;
    }

    match set_clipboard_snapshot(previous_clipboard, options) {
        Ok(_) => {
            let mut status = json!({
                "scheduled": false,
                "attempted": true,
                "succeeded": true,
                "skippedReason": Value::Null,
                "errorCode": Value::Null,
            });
            if let Some(object) = status.as_object_mut() {
                if let Some(summary) = previous_clipboard.summary().as_object() {
                    for (key, value) in summary {
                        object.insert(key.clone(), value.clone());
                    }
                }
            }
            status
        }
        Err(err) => {
            let mut status = json!({
                "scheduled": false,
                "attempted": true,
                "succeeded": false,
                "skippedReason": "restoreFailed",
                "errorCode": err.code,
            });
            if let Some(object) = status.as_object_mut() {
                if let Some(summary) = previous_clipboard.summary().as_object() {
                    for (key, value) in summary {
                        object.insert(key.clone(), value.clone());
                    }
                }
            }
            status
        }
    }
}

#[cfg(windows)]
struct PipeSecurityAttributes {
    security_descriptor: windows_sys::Win32::Security::PSECURITY_DESCRIPTOR,
    attributes: windows_sys::Win32::Security::SECURITY_ATTRIBUTES,
}

#[cfg(windows)]
impl PipeSecurityAttributes {
    fn as_ptr(&self) -> *const windows_sys::Win32::Security::SECURITY_ATTRIBUTES {
        &self.attributes
    }
}

#[cfg(windows)]
impl Drop for PipeSecurityAttributes {
    fn drop(&mut self) {
        if !self.security_descriptor.is_null() {
            unsafe {
                let _ = windows_sys::Win32::Foundation::LocalFree(self.security_descriptor as _);
            }
        }
    }
}

fn shell_ipc_pipe_security_sddl(logon_sid: Option<&str>) -> String {
    match logon_sid {
        Some(sid) if !sid.trim().is_empty() => {
            format!("D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;{sid})")
        }
        _ => SHELL_IPC_PIPE_SECURITY_FALLBACK_SDDL.to_string(),
    }
}

#[cfg(windows)]
struct TokenHandle(windows_sys::Win32::Foundation::HANDLE);

#[cfg(windows)]
impl Drop for TokenHandle {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                let _ = windows_sys::Win32::Foundation::CloseHandle(self.0);
            }
        }
    }
}

#[cfg(windows)]
fn sid_to_string(sid: windows_sys::Win32::Security::PSID) -> Result<String, String> {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::{GetLastError, LocalFree},
        Security::Authorization::ConvertSidToStringSidW,
    };

    let mut string_sid: windows_sys::core::PWSTR = ptr::null_mut();
    let converted = unsafe { ConvertSidToStringSidW(sid, &mut string_sid) };
    if converted == 0 || string_sid.is_null() {
        return Err(format!("ConvertSidToStringSidW failed with {}", unsafe {
            GetLastError()
        }));
    }

    let mut len = 0usize;
    unsafe {
        while *string_sid.add(len) != 0 {
            len += 1;
        }
    }
    let value = unsafe { String::from_utf16_lossy(std::slice::from_raw_parts(string_sid, len)) };
    unsafe {
        let _ = LocalFree(string_sid as _);
    }
    Ok(value)
}

#[cfg(windows)]
fn current_logon_sid_string() -> Result<String, String> {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::{GetLastError, HANDLE},
        Security::{GetTokenInformation, TokenGroups, TOKEN_GROUPS, TOKEN_QUERY},
        System::Threading::{GetCurrentProcess, OpenProcessToken},
    };

    let mut token: HANDLE = ptr::null_mut();
    let opened = unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) };
    if opened == 0 || token.is_null() {
        return Err(format!("OpenProcessToken failed with {}", unsafe {
            GetLastError()
        }));
    }
    let token = TokenHandle(token);

    let mut needed = 0u32;
    unsafe {
        let _ = GetTokenInformation(token.0, TokenGroups, ptr::null_mut(), 0, &mut needed);
    }
    if needed == 0 {
        return Err(format!(
            "GetTokenInformation(TokenGroups) returned zero size with {}",
            unsafe { GetLastError() }
        ));
    }

    let mut buffer = vec![0u8; needed as usize];
    let read = unsafe {
        GetTokenInformation(
            token.0,
            TokenGroups,
            buffer.as_mut_ptr().cast(),
            needed,
            &mut needed,
        )
    };
    if read == 0 {
        return Err(format!(
            "GetTokenInformation(TokenGroups) failed with {}",
            unsafe { GetLastError() }
        ));
    }

    let groups = buffer.as_ptr().cast::<TOKEN_GROUPS>();
    let group_count = unsafe { (*groups).GroupCount as usize };
    let first_group = unsafe { (*groups).Groups.as_ptr() };
    for index in 0..group_count {
        let group = unsafe { *first_group.add(index) };
        if (group.Attributes & SE_GROUP_LOGON_ID_MASK) == SE_GROUP_LOGON_ID_MASK {
            return sid_to_string(group.Sid);
        }
    }

    Err("current token does not include a logon SID group".to_string())
}

#[cfg(windows)]
fn create_shell_ipc_security_attributes() -> Result<PipeSecurityAttributes, String> {
    use std::{ffi::OsStr, os::windows::ffi::OsStrExt, ptr};
    use windows_sys::Win32::{
        Foundation::GetLastError,
        Security::{
            Authorization::{
                ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
            },
            PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES,
        },
    };

    let logon_sid = current_logon_sid_string().ok();
    let sddl_text = shell_ipc_pipe_security_sddl(logon_sid.as_deref());
    let sddl: Vec<u16> = OsStr::new(&sddl_text)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let mut security_descriptor: PSECURITY_DESCRIPTOR = ptr::null_mut();
    let converted = unsafe {
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl.as_ptr(),
            SDDL_REVISION_1,
            &mut security_descriptor,
            ptr::null_mut(),
        )
    };
    if converted == 0 || security_descriptor.is_null() {
        return Err(format!(
            "ConvertStringSecurityDescriptorToSecurityDescriptorW failed with {}",
            unsafe { GetLastError() }
        ));
    }

    Ok(PipeSecurityAttributes {
        security_descriptor,
        attributes: SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: security_descriptor,
            bInheritHandle: 0,
        },
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum LifecycleStartResource {
    Capture(String),
    Prewarm(String),
    Meeting(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct ResponseDelivery {
    lifecycle_start: Option<LifecycleStartResource>,
    api_version: String,
    request_id: String,
}

impl LifecycleStartResource {
    fn cleanup(&self) -> bool {
        let result = match self {
            Self::Capture(stream_id) => {
                call_audio_sidecar_command("captureStop", json!({"streamId": stream_id}))
            }
            Self::Prewarm(prewarm_id) => {
                call_audio_sidecar_command("prewarmStop", json!({"prewarmId": prewarm_id}))
            }
            Self::Meeting(meeting_capture_id) => call_audio_sidecar_command(
                "meetingCaptureStop",
                json!({"meetingCaptureId": meeting_capture_id}),
            ),
        };
        result.success
    }
}

fn lifecycle_start_resource(
    request_raw: &str,
    response_raw: &str,
) -> Option<LifecycleStartResource> {
    let request: Value = serde_json::from_str(request_raw).ok()?;
    let response: Value = serde_json::from_str(response_raw.trim()).ok()?;
    if !response
        .get("success")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return None;
    }
    let command = request.get("command").and_then(Value::as_str)?;
    let payload = response.get("payload")?;
    let bounded_id = |field: &str| {
        let value = payload.get(field).and_then(Value::as_str)?.trim();
        (!value.is_empty() && value.len() <= 96).then(|| value.to_string())
    };
    match command {
        "audioCaptureStart" => bounded_id("streamId").map(LifecycleStartResource::Capture),
        "audioCaptureStop"
            if payload
                .get("demotedToPrewarm")
                .and_then(Value::as_bool)
                .unwrap_or(false) =>
        {
            bounded_id("prewarmId").map(LifecycleStartResource::Prewarm)
        }
        "audioPrewarmStart" => bounded_id("prewarmId").map(LifecycleStartResource::Prewarm),
        "audioMeetingStart" | "audioMeetingResume" => {
            bounded_id("captureId").map(LifecycleStartResource::Meeting)
        }
        _ => None,
    }
}

fn response_delivery(request_raw: &str, response_raw: &str) -> Option<ResponseDelivery> {
    let request: Value = serde_json::from_str(request_raw).ok()?;
    let response: Value = serde_json::from_str(response_raw.trim()).ok()?;
    let api_version = request.get("apiVersion").and_then(Value::as_str)?.trim();
    let request_id = request.get("requestId").and_then(Value::as_str)?.trim();
    if api_version.is_empty()
        || api_version.len() > 16
        || request_id.is_empty()
        || request_id.len() > 128
        || !response.get("success").is_some_and(Value::is_boolean)
        || response.get("apiVersion").and_then(Value::as_str) != Some(api_version)
        || response.get("requestId").and_then(Value::as_str) != Some(request_id)
    {
        return None;
    }
    Some(ResponseDelivery {
        lifecycle_start: lifecycle_start_resource(request_raw, response_raw),
        api_version: api_version.to_string(),
        request_id: request_id.to_string(),
    })
}

fn response_ack_matches(raw: &str, delivery: &ResponseDelivery) -> bool {
    let acknowledgement: Value = match serde_json::from_str(raw.trim()) {
        Ok(value) => value,
        Err(_) => return false,
    };
    acknowledgement.get("type").and_then(Value::as_str) == Some("responseAck")
        && acknowledgement.get("apiVersion").and_then(Value::as_str)
            == Some(delivery.api_version.as_str())
        && acknowledgement.get("requestId").and_then(Value::as_str)
            == Some(delivery.request_id.as_str())
}

#[cfg(windows)]
fn run_shell_ipc_server<L>(config: ShellIpcConfig, stop: Arc<AtomicBool>, log: &mut L)
where
    L: FnMut(String),
{
    log(format!(
        "shell IPC server starting pipe_hash={}",
        config.pipe_name_hash()
    ));
    let mut workers = Vec::<JoinHandle<Result<(), String>>>::new();
    while !stop.load(Ordering::SeqCst) {
        reap_finished_shell_ipc_workers(&mut workers, log);
        if workers.len() >= SHELL_IPC_CLIENT_WORKER_LIMIT {
            thread::sleep(Duration::from_millis(5));
            continue;
        }

        match accept_shell_ipc_client(&config) {
            Ok(pipe) => {
                if stop.load(Ordering::SeqCst) {
                    disconnect_and_close_pipe(pipe);
                    break;
                }

                let pipe_value = pipe as usize;
                let expected_token = config.token.clone();
                let stop_for_worker = Arc::clone(&stop);
                match thread::Builder::new()
                    .name("shell-ipc-client".to_string())
                    .spawn(move || {
                        let pipe = pipe_value as windows_sys::Win32::Foundation::HANDLE;
                        let _pipe_guard = ConnectedPipeGuard::new(pipe);
                        match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                            serve_connected_client(pipe, &expected_token, &stop_for_worker)
                        })) {
                            Ok(result) => result,
                            Err(_) => Err("shell IPC client command panicked".to_string()),
                        }
                    }) {
                    Ok(worker) => workers.push(worker),
                    Err(err) => {
                        disconnect_and_close_pipe(pipe);
                        log(format!("shell IPC client worker could not start: {err}"));
                    }
                }
            }
            Err(err) => {
                if !stop.load(Ordering::SeqCst) {
                    log(format!("shell IPC request failed: {err}"));
                }
            }
        }
    }

    let shutdown_deadline = Instant::now() + Duration::from_millis(SHELL_IPC_SHUTDOWN_GRACE_MS);
    while !workers.is_empty() && Instant::now() < shutdown_deadline {
        reap_finished_shell_ipc_workers(&mut workers, log);
        if !workers.is_empty() {
            thread::sleep(Duration::from_millis(5));
        }
    }
    reap_finished_shell_ipc_workers(&mut workers, log);
    if !workers.is_empty() {
        log(format!(
            "shell IPC server detached {} client worker(s) during shutdown",
            workers.len()
        ));
    }
    log("shell IPC server stopped".to_string());
}

#[cfg(windows)]
fn reap_finished_shell_ipc_workers<L>(
    workers: &mut Vec<JoinHandle<Result<(), String>>>,
    log: &mut L,
) where
    L: FnMut(String),
{
    let mut index = 0usize;
    while index < workers.len() {
        if !workers[index].is_finished() {
            index += 1;
            continue;
        }

        let worker = workers.swap_remove(index);
        match worker.join() {
            Ok(Ok(())) => {}
            Ok(Err(err)) => log(format!("shell IPC request failed: {err}")),
            Err(_) => log("shell IPC client worker panicked".to_string()),
        }
    }
}

#[cfg(windows)]
fn accept_shell_ipc_client(
    config: &ShellIpcConfig,
) -> Result<windows_sys::Win32::Foundation::HANDLE, String> {
    use std::{ffi::OsStr, os::windows::ffi::OsStrExt, ptr};
    use windows_sys::Win32::{
        Foundation::{
            CloseHandle, GetLastError, ERROR_PIPE_CONNECTED, HANDLE, INVALID_HANDLE_VALUE,
        },
        Storage::FileSystem::PIPE_ACCESS_DUPLEX,
        System::Pipes::{
            ConnectNamedPipe, CreateNamedPipeW, PIPE_READMODE_MESSAGE, PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_TYPE_MESSAGE, PIPE_WAIT,
        },
    };

    let name: Vec<u16> = OsStr::new(&config.pipe_name)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let security_attributes = create_shell_ipc_security_attributes()?;
    let pipe: HANDLE = unsafe {
        CreateNamedPipeW(
            name.as_ptr(),
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            SHELL_IPC_PIPE_INSTANCE_LIMIT,
            PIPE_BUFFER_BYTES,
            PIPE_BUFFER_BYTES,
            250,
            security_attributes.as_ptr(),
        )
    };
    if pipe == INVALID_HANDLE_VALUE {
        return Err(format!("CreateNamedPipeW failed with {}", unsafe {
            GetLastError()
        }));
    }

    let connected = unsafe { ConnectNamedPipe(pipe, ptr::null_mut()) } != 0
        || unsafe { GetLastError() } == ERROR_PIPE_CONNECTED;
    if !connected {
        let err = unsafe { GetLastError() };
        unsafe {
            CloseHandle(pipe);
        }
        return Err(format!("ConnectNamedPipe failed with {err}"));
    }

    Ok(pipe)
}

#[cfg(windows)]
fn serve_connected_client(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    expected_token: &str,
    stop: &AtomicBool,
) -> Result<(), String> {
    let result = match handle_connected_client(pipe, expected_token, stop) {
        Ok(ClientServiceOutcome::ResponseWritten {
            delivery: Some(delivery),
        }) => {
            let acknowledgement = wait_for_response_ack(pipe, stop, &delivery);
            if acknowledgement.was_acknowledged() {
                Ok(())
            } else if let Some(resource) = delivery.lifecycle_start {
                let cleanup_succeeded = resource.cleanup();
                Err(format!(
                    "shell IPC lifecycle response acknowledgement failed: outcome={}; cleanup_success={cleanup_succeeded}",
                    acknowledgement.diagnostic_code()
                ))
            } else {
                Err(format!(
                    "shell IPC response acknowledgement failed: outcome={}",
                    acknowledgement.diagnostic_code()
                ))
            }
        }
        Ok(ClientServiceOutcome::ResponseWritten { delivery: None }) => Ok(()),
        Ok(ClientServiceOutcome::ClosedWithoutResponse) => Ok(()),
        Err(err) => Err(err),
    };
    result
}

#[cfg(windows)]
fn wait_for_response_ack(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    stop: &AtomicBool,
    delivery: &ResponseDelivery,
) -> ResponseAckOutcome {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::GetLastError, Storage::FileSystem::ReadFile, System::Pipes::PeekNamedPipe,
    };

    // Client disconnect is not proof of delivery: a Python ReadFile timeout also cancels and
    // closes the pipe. Every complete response waits for a bounded, request-bound ACK. Only a
    // successful audio lifecycle start attaches cleanup ownership to that delivery record.
    let deadline = Instant::now() + Duration::from_millis(CLIENT_RESPONSE_ACK_TIMEOUT_MS);
    let mut acknowledgement = Vec::<u8>::new();
    while Instant::now() < deadline {
        if stop.load(Ordering::SeqCst) {
            return ResponseAckOutcome::ServerStopping;
        }
        let mut available = 0u32;
        let connected = unsafe {
            PeekNamedPipe(
                pipe,
                ptr::null_mut(),
                0,
                ptr::null_mut(),
                &mut available,
                ptr::null_mut(),
            )
        } != 0;
        if !connected {
            return ResponseAckOutcome::Disconnected;
        }
        if available == 0 {
            thread::sleep(Duration::from_millis(2));
            continue;
        }

        let mut buffer = [0u8; 256];
        let mut bytes_read = 0u32;
        let bytes_to_read = available.min(buffer.len() as u32);
        let ok = unsafe {
            ReadFile(
                pipe,
                buffer.as_mut_ptr(),
                bytes_to_read,
                &mut bytes_read,
                ptr::null_mut(),
            )
        };
        let read_error = if ok == 0 {
            unsafe { GetLastError() }
        } else {
            0
        };
        let read_status = match pipe_read_chunk_status(ok, bytes_read, read_error) {
            Ok(status) => status,
            Err(_) => return ResponseAckOutcome::Disconnected,
        };
        if matches!(read_status, PipeReadChunkStatus::Finished) {
            return ResponseAckOutcome::Disconnected;
        }
        acknowledgement.extend_from_slice(&buffer[..bytes_read as usize]);
        if acknowledgement.len() > MAX_RESPONSE_ACK_BYTES {
            return ResponseAckOutcome::Invalid;
        }
        if let Some(newline_at) = acknowledgement.iter().position(|byte| *byte == b'\n') {
            let first_line = &acknowledgement[..newline_at];
            let raw = String::from_utf8_lossy(first_line);
            return if response_ack_matches(raw.as_ref(), delivery) {
                ResponseAckOutcome::Acknowledged
            } else {
                ResponseAckOutcome::Invalid
            };
        }
    }
    ResponseAckOutcome::TimedOut
}

#[cfg(windows)]
fn disconnect_and_close_pipe(pipe: windows_sys::Win32::Foundation::HANDLE) {
    use windows_sys::Win32::{Foundation::CloseHandle, System::Pipes::DisconnectNamedPipe};

    unsafe {
        let _ = DisconnectNamedPipe(pipe);
        let _ = CloseHandle(pipe);
    }
}

#[cfg(windows)]
struct ConnectedPipeGuard {
    pipe: windows_sys::Win32::Foundation::HANDLE,
}

#[cfg(windows)]
impl ConnectedPipeGuard {
    fn new(pipe: windows_sys::Win32::Foundation::HANDLE) -> Self {
        Self { pipe }
    }
}

#[cfg(windows)]
impl Drop for ConnectedPipeGuard {
    fn drop(&mut self) {
        disconnect_and_close_pipe(self.pipe);
    }
}

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ResponseAckOutcome {
    Acknowledged,
    Invalid,
    Disconnected,
    TimedOut,
    ServerStopping,
}

#[cfg(windows)]
impl ResponseAckOutcome {
    fn was_acknowledged(self) -> bool {
        self == Self::Acknowledged
    }

    fn diagnostic_code(self) -> &'static str {
        match self {
            Self::Acknowledged => "acknowledged",
            Self::Invalid => "invalid",
            Self::Disconnected => "disconnected",
            Self::TimedOut => "timedOut",
            Self::ServerStopping => "serverStopping",
        }
    }
}

#[cfg(windows)]
#[derive(Debug, Clone, PartialEq, Eq)]
enum ClientServiceOutcome {
    ResponseWritten { delivery: Option<ResponseDelivery> },
    ClosedWithoutResponse,
}

#[cfg(windows)]
fn handle_connected_client(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    expected_token: &str,
    stop: &AtomicBool,
) -> Result<ClientServiceOutcome, String> {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::GetLastError, Storage::FileSystem::ReadFile, System::Pipes::PeekNamedPipe,
    };

    let mut request = Vec::<u8>::new();
    let read_started = Instant::now();
    loop {
        if stop.load(Ordering::SeqCst) {
            return Ok(ClientServiceOutcome::ClosedWithoutResponse);
        }
        if read_started.elapsed() > Duration::from_millis(CLIENT_READ_TIMEOUT_MS) {
            return write_response(
                pipe,
                &response_line(
                    "",
                    false,
                    "readTimeout",
                    "shell IPC client did not send a complete request in time",
                    read_started,
                    json!({}),
                ),
            )
            .map(|_| ClientServiceOutcome::ResponseWritten { delivery: None });
        }

        let mut available = 0u32;
        let peek_ok = unsafe {
            PeekNamedPipe(
                pipe,
                ptr::null_mut(),
                0,
                ptr::null_mut(),
                &mut available,
                ptr::null_mut(),
            )
        };
        if peek_ok == 0 {
            return Err(format!("PeekNamedPipe failed with {}", unsafe {
                GetLastError()
            }));
        }
        if available == 0 {
            thread::sleep(Duration::from_millis(5));
            continue;
        }

        let mut buffer = [0u8; 4096];
        let mut bytes_read = 0u32;
        let bytes_to_read = available.min(buffer.len() as u32);
        let ok = unsafe {
            ReadFile(
                pipe,
                buffer.as_mut_ptr(),
                bytes_to_read,
                &mut bytes_read,
                ptr::null_mut(),
            )
        };
        let read_error = if ok == 0 {
            unsafe { GetLastError() }
        } else {
            0
        };
        let read_status = pipe_read_chunk_status(ok, bytes_read, read_error)?;
        if matches!(read_status, PipeReadChunkStatus::Finished) {
            return Ok(ClientServiceOutcome::ClosedWithoutResponse);
        }
        request.extend_from_slice(&buffer[..bytes_read as usize]);
        if request.len() > MAX_REQUEST_BYTES {
            return write_response(
                pipe,
                &response_line(
                    "",
                    false,
                    "payloadTooLarge",
                    "shell IPC request exceeded size limit",
                    Instant::now(),
                    json!({}),
                ),
            )
            .map(|_| ClientServiceOutcome::ResponseWritten { delivery: None });
        }
        if request.contains(&b'\n') {
            break;
        }
    }

    let first_line = request
        .split(|byte| *byte == b'\n')
        .next()
        .unwrap_or_default();
    let raw = String::from_utf8_lossy(first_line);
    let response = handle_shell_ipc_request(raw.trim(), expected_token);
    let delivery = response_delivery(raw.trim(), &response);
    match write_response(pipe, &response) {
        Ok(()) => Ok(ClientServiceOutcome::ResponseWritten { delivery }),
        Err(err) => {
            if let Some(resource) = delivery.and_then(|value| value.lifecycle_start) {
                let cleanup_succeeded = resource.cleanup();
                Err(format!(
                    "{err}; lifecycle start cleanup_success={cleanup_succeeded}"
                ))
            } else {
                Err(err)
            }
        }
    }
}

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PipeReadChunkStatus {
    Complete,
    MoreData,
    Finished,
}

#[cfg(windows)]
fn pipe_read_chunk_status(
    ok: i32,
    bytes_read: u32,
    error_code: u32,
) -> Result<PipeReadChunkStatus, String> {
    use windows_sys::Win32::Foundation::ERROR_MORE_DATA;

    if ok != 0 {
        return if bytes_read == 0 {
            Ok(PipeReadChunkStatus::Finished)
        } else {
            Ok(PipeReadChunkStatus::Complete)
        };
    }

    if error_code == ERROR_MORE_DATA && bytes_read > 0 {
        return Ok(PipeReadChunkStatus::MoreData);
    }

    Err(format!("ReadFile failed with {error_code}"))
}

#[cfg(windows)]
fn write_response(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    response: &str,
) -> Result<(), String> {
    use std::ptr;
    use windows_sys::Win32::Storage::FileSystem::WriteFile;

    let bytes = response.as_bytes();
    let mut written = 0u32;
    let ok = unsafe {
        WriteFile(
            pipe,
            bytes.as_ptr(),
            bytes.len() as u32,
            &mut written,
            ptr::null_mut(),
        )
    };
    if ok == 0 || written as usize != bytes.len() {
        return Err("WriteFile failed for shell IPC response".to_string());
    }
    Ok(())
}

#[cfg(windows)]
fn wake_pipe_server(pipe_name: &str) {
    use std::{ffi::OsStr, os::windows::ffi::OsStrExt, ptr};
    use windows_sys::Win32::{
        Foundation::{CloseHandle, GENERIC_READ, GENERIC_WRITE, INVALID_HANDLE_VALUE},
        Storage::FileSystem::{CreateFileW, OPEN_EXISTING},
    };

    let name: Vec<u16> = OsStr::new(pipe_name)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let handle = unsafe {
        CreateFileW(
            name.as_ptr(),
            GENERIC_READ | GENERIC_WRITE,
            0,
            ptr::null(),
            OPEN_EXISTING,
            0,
            ptr::null_mut(),
        )
    };
    if handle != INVALID_HANDLE_VALUE {
        unsafe {
            CloseHandle(handle);
        }
    }
}

#[cfg(not(windows))]
fn wake_pipe_server(_pipe_name: &str) {}
