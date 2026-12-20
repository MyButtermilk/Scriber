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
unsafe impl Send for PipeSecurityAttributes {}

#[cfg(windows)]
unsafe impl Sync for PipeSecurityAttributes {}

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

#[cfg(windows)]
fn cached_shell_ipc_security_attributes() -> Result<&'static PipeSecurityAttributes, String> {
    static CACHED: OnceLock<Result<PipeSecurityAttributes, String>> = OnceLock::new();
    match CACHED.get_or_init(create_shell_ipc_security_attributes) {
        Ok(attributes) => Ok(attributes),
        Err(err) => Err(err.clone()),
    }
}

#[cfg(windows)]
struct EventHandle(windows_sys::Win32::Foundation::HANDLE);

#[cfg(windows)]
unsafe impl Send for EventHandle {}

#[cfg(windows)]
unsafe impl Sync for EventHandle {}

#[cfg(windows)]
impl EventHandle {
    fn new_manual_reset() -> Result<Self, String> {
        use std::ptr;
        use windows_sys::Win32::{Foundation::GetLastError, System::Threading::CreateEventW};

        let handle = unsafe { CreateEventW(ptr::null(), 1, 0, ptr::null()) };
        if handle.is_null() {
            return Err(format!("CreateEventW failed with {}", unsafe {
                GetLastError()
            }));
        }
        Ok(Self(handle))
    }

    fn raw(&self) -> windows_sys::Win32::Foundation::HANDLE {
        self.0
    }

    fn set(&self) {
        use windows_sys::Win32::System::Threading::SetEvent;

        unsafe {
            let _ = SetEvent(self.0);
        }
    }

    fn reset(&self) -> Result<(), String> {
        use windows_sys::Win32::{Foundation::GetLastError, System::Threading::ResetEvent};

        if unsafe { ResetEvent(self.0) } == 0 {
            return Err(format!("ResetEvent failed with {}", unsafe {
                GetLastError()
            }));
        }
        Ok(())
    }
}

#[cfg(windows)]
impl Drop for EventHandle {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                let _ = windows_sys::Win32::Foundation::CloseHandle(self.0);
            }
        }
    }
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

impl ResponseDelivery {
    fn requires_ack(&self) -> bool {
        self.lifecycle_start.is_some()
    }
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

fn lifecycle_start_resource_from_parts(
    command: &str,
    success: bool,
    payload: &Value,
) -> Option<LifecycleStartResource> {
    if !success {
        return None;
    }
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

fn build_response_delivery(
    api_version: &str,
    request_id: &str,
    command: &str,
    success: bool,
    payload: &Value,
) -> Option<ResponseDelivery> {
    let api_version = api_version.trim();
    let request_id = request_id.trim();
    if api_version.is_empty()
        || api_version.len() > 16
        || request_id.is_empty()
        || request_id.len() > 128
    {
        return None;
    }
    Some(ResponseDelivery {
        lifecycle_start: lifecycle_start_resource_from_parts(command, success, payload),
        api_version: api_version.to_string(),
        request_id: request_id.to_string(),
    })
}

#[allow(dead_code)]
fn lifecycle_start_resource(
    request_raw: &str,
    response_raw: &str,
) -> Option<LifecycleStartResource> {
    let request: Value = serde_json::from_str(request_raw).ok()?;
    let response: Value = serde_json::from_str(response_raw.trim()).ok()?;
    let success = response
        .get("success")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let command = request.get("command").and_then(Value::as_str)?;
    let payload = response.get("payload")?;
    lifecycle_start_resource_from_parts(command, success, payload)
}

#[allow(dead_code)]
fn response_delivery(request_raw: &str, response_raw: &str) -> Option<ResponseDelivery> {
    let request: Value = serde_json::from_str(request_raw).ok()?;
    let response: Value = serde_json::from_str(response_raw.trim()).ok()?;
    let api_version = request.get("apiVersion").and_then(Value::as_str)?.trim();
    let request_id = request.get("requestId").and_then(Value::as_str)?.trim();
    let success = response.get("success").and_then(Value::as_bool)?;
    if api_version.is_empty()
        || api_version.len() > 16
        || request_id.is_empty()
        || request_id.len() > 128
        || response.get("apiVersion").and_then(Value::as_str) != Some(api_version)
        || response.get("requestId").and_then(Value::as_str) != Some(request_id)
    {
        return None;
    }
    let command = request
        .get("command")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let payload = response.get("payload").unwrap_or(&Value::Null);
    Some(ResponseDelivery {
        lifecycle_start: lifecycle_start_resource_from_parts(command, success, payload),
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
fn is_unsolicited_response_ack(raw: &str) -> bool {
    if !raw.contains("responseAck") {
        return false;
    }
    serde_json::from_str::<Value>(raw)
        .ok()
        .and_then(|value| {
            value
                .get("type")
                .and_then(Value::as_str)
                .map(|kind| kind == "responseAck")
        })
        .unwrap_or(false)
}

#[cfg(windows)]
fn run_shell_ipc_server<L>(
    config: ShellIpcConfig,
    stop: Arc<AtomicBool>,
    shutdown_event: Arc<EventHandle>,
    log: &mut L,
) where
    L: FnMut(String),
{
    use std::sync::mpsc;

    log(format!(
        "shell IPC server starting pipe_hash={}",
        config.pipe_name_hash()
    ));

    let (log_tx, log_rx) = mpsc::channel::<String>();
    let mut workers = Vec::<JoinHandle<()>>::with_capacity(SHELL_IPC_CLIENT_WORKER_LIMIT + 1);

    for worker_index in 0..SHELL_IPC_CLIENT_WORKER_LIMIT {
        let pipe_name = config.pipe_name.clone();
        let expected_token = config.token.clone();
        let stop_for_worker = Arc::clone(&stop);
        let shutdown_for_worker = Arc::clone(&shutdown_event);
        let log_tx_for_worker = log_tx.clone();
        match thread::Builder::new()
            .name(format!("shell-ipc-worker-{worker_index}"))
            .spawn(move || {
                run_persistent_pipe_worker(
                    &pipe_name,
                    SHELL_IPC_PIPE_INSTANCE_LIMIT,
                    &expected_token,
                    false,
                    &stop_for_worker,
                    &shutdown_for_worker,
                    &log_tx_for_worker,
                );
            }) {
            Ok(worker) => workers.push(worker),
            Err(err) => log(format!(
                "shell IPC control worker {worker_index} could not start: {err}"
            )),
        }
    }

    {
        let audio_pipe_name = shell_ipc_audio_lane_pipe_name(&config.pipe_name);
        let expected_token = config.token.clone();
        let stop_for_worker = Arc::clone(&stop);
        let shutdown_for_worker = Arc::clone(&shutdown_event);
        let log_tx_for_worker = log_tx.clone();
        match thread::Builder::new()
            .name("shell-ipc-audio-lane".to_string())
            .spawn(move || {
                run_persistent_pipe_worker(
                    &audio_pipe_name,
                    SHELL_IPC_AUDIO_LANE_PIPE_INSTANCE_LIMIT,
                    &expected_token,
                    true,
                    &stop_for_worker,
                    &shutdown_for_worker,
                    &log_tx_for_worker,
                );
            }) {
            Ok(worker) => workers.push(worker),
            Err(err) => log(format!(
                "shell IPC audio lane worker could not start: {err}"
            )),
        }
    }

    drop(log_tx);

    while !stop.load(Ordering::SeqCst) {
        match log_rx.recv_timeout(Duration::from_millis(25)) {
            Ok(message) => log(message),
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }

    shutdown_event.set();

    let shutdown_deadline = Instant::now() + Duration::from_millis(SHELL_IPC_SHUTDOWN_GRACE_MS);
    while !workers.is_empty() && Instant::now() < shutdown_deadline {
        let mut index = 0usize;
        while index < workers.len() {
            if workers[index].is_finished() {
                let worker = workers.swap_remove(index);
                if worker.join().is_err() {
                    log("shell IPC worker panicked".to_string());
                }
            } else {
                index += 1;
            }
        }
        while let Ok(message) = log_rx.try_recv() {
            log(message);
        }
        if !workers.is_empty() {
            thread::sleep(Duration::from_millis(2));
        }
    }
    while let Ok(message) = log_rx.try_recv() {
        log(message);
    }
    if !workers.is_empty() {
        log(format!(
            "shell IPC server detached {} client worker(s) during shutdown",
            workers.len()
        ));
    }
    log("shell IPC server stopped".to_string());
}

#[cfg(windows)]
fn create_overlapped_pipe_instance(
    pipe_name: &str,
    max_instances: u32,
) -> Result<windows_sys::Win32::Foundation::HANDLE, String> {
    use std::{ffi::OsStr, os::windows::ffi::OsStrExt};
    use windows_sys::Win32::{
        Foundation::{GetLastError, HANDLE, INVALID_HANDLE_VALUE},
        Storage::FileSystem::{FILE_FLAG_OVERLAPPED, PIPE_ACCESS_DUPLEX},
        System::Pipes::{
            CreateNamedPipeW, PIPE_READMODE_MESSAGE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_MESSAGE,
            PIPE_WAIT,
        },
    };

    let name: Vec<u16> = OsStr::new(pipe_name)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let security_attributes = cached_shell_ipc_security_attributes()?;
    let pipe: HANDLE = unsafe {
        CreateNamedPipeW(
            name.as_ptr(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            max_instances,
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
    Ok(pipe)
}

#[cfg(windows)]
fn run_persistent_pipe_worker(
    pipe_name: &str,
    max_instances: u32,
    expected_token: &str,
    audio_lane_only: bool,
    stop: &AtomicBool,
    shutdown_event: &EventHandle,
    log_tx: &std::sync::mpsc::Sender<String>,
) {
    use windows_sys::Win32::System::Pipes::DisconnectNamedPipe;

    let io_event = match EventHandle::new_manual_reset() {
        Ok(event) => event,
        Err(err) => {
            let _ = log_tx.send(format!(
                "shell IPC worker failed to create I/O event: {err}"
            ));
            return;
        }
    };
    let pipe = match create_overlapped_pipe_instance(pipe_name, max_instances) {
        Ok(pipe) => pipe,
        Err(err) => {
            let _ = log_tx.send(format!("shell IPC worker failed to create pipe: {err}"));
            return;
        }
    };
    let _pipe_guard = ConnectedPipeGuard::new(pipe);
    let mut read_buffer = vec![0u8; 4096];
    let mut request_buffer = Vec::<u8>::with_capacity(4096);
    let mut pending_bytes = Vec::<u8>::new();

    while !stop.load(Ordering::SeqCst) {
        match connect_named_pipe_overlapped(pipe, &io_event, shutdown_event, stop) {
            Ok(true) => {
                pending_bytes.clear();
                let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    serve_persistent_client(
                        pipe,
                        expected_token,
                        audio_lane_only,
                        &io_event,
                        shutdown_event,
                        stop,
                        &mut read_buffer,
                        &mut request_buffer,
                        &mut pending_bytes,
                    )
                }));
                unsafe {
                    let _ = DisconnectNamedPipe(pipe);
                }
                match outcome {
                    Ok(Ok(())) => {}
                    Ok(Err(err)) => {
                        if !stop.load(Ordering::SeqCst) {
                            let _ = log_tx.send(format!("shell IPC request failed: {err}"));
                        }
                    }
                    Err(_) => {
                        let _ = log_tx.send("shell IPC client worker panicked".to_string());
                    }
                }
            }
            Ok(false) => break,
            Err(err) => {
                unsafe {
                    let _ = DisconnectNamedPipe(pipe);
                }
                if !stop.load(Ordering::SeqCst) {
                    let _ = log_tx.send(format!("shell IPC connect failed: {err}"));
                    thread::sleep(Duration::from_millis(5));
                }
            }
        }
    }
}

#[cfg(windows)]
fn cancel_and_drain_overlapped(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    overlapped: &mut windows_sys::Win32::System::IO::OVERLAPPED,
) {
    use windows_sys::Win32::System::IO::{CancelIoEx, GetOverlappedResult};

    unsafe {
        let _ = CancelIoEx(pipe, overlapped);
        let mut transferred = 0u32;
        let _ = GetOverlappedResult(pipe, overlapped, &mut transferred, 1);
    }
}

#[cfg(windows)]
fn connect_named_pipe_overlapped(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    io_event: &EventHandle,
    shutdown_event: &EventHandle,
    stop: &AtomicBool,
) -> Result<bool, String> {
    use windows_sys::Win32::{
        Foundation::{GetLastError, ERROR_IO_PENDING, ERROR_PIPE_CONNECTED, WAIT_OBJECT_0},
        System::{
            Pipes::ConnectNamedPipe,
            Threading::{WaitForMultipleObjects, INFINITE},
            IO::{GetOverlappedResult, OVERLAPPED},
        },
    };

    if stop.load(Ordering::SeqCst) {
        return Ok(false);
    }
    io_event.reset()?;
    let mut overlapped: OVERLAPPED = unsafe { std::mem::zeroed() };
    overlapped.hEvent = io_event.raw();
    let ok = unsafe { ConnectNamedPipe(pipe, &mut overlapped) };
    if ok != 0 {
        return Ok(true);
    }
    let err = unsafe { GetLastError() };
    if err == ERROR_PIPE_CONNECTED {
        return Ok(true);
    }
    if err != ERROR_IO_PENDING {
        return Err(format!("ConnectNamedPipe failed with {err}"));
    }

    let handles = [io_event.raw(), shutdown_event.raw()];
    let wait_result = unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, INFINITE) };
    if wait_result == WAIT_OBJECT_0 {
        let mut transferred = 0u32;
        if unsafe { GetOverlappedResult(pipe, &overlapped, &mut transferred, 0) } != 0 {
            return Ok(true);
        }
        let overlapped_err = unsafe { GetLastError() };
        if overlapped_err == ERROR_PIPE_CONNECTED {
            return Ok(true);
        }
        return Err(format!(
            "ConnectNamedPipe GetOverlappedResult failed with {overlapped_err}"
        ));
    }

    cancel_and_drain_overlapped(pipe, &mut overlapped);
    if wait_result == WAIT_OBJECT_0 + 1 || stop.load(Ordering::SeqCst) {
        return Ok(false);
    }
    Err(format!(
        "WaitForMultipleObjects(ConnectNamedPipe) failed with {wait_result}"
    ))
}

#[cfg(windows)]
enum OverlappedReadOutcome {
    Data(usize),
    MoreData(usize),
    Disconnected,
    TimedOut,
    ServerStopping,
}

#[cfg(windows)]
fn read_pipe_chunk_overlapped(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    buffer: &mut [u8],
    io_event: &EventHandle,
    shutdown_event: &EventHandle,
    stop: &AtomicBool,
    timeout_ms: u32,
) -> Result<OverlappedReadOutcome, String> {
    use windows_sys::Win32::{
        Foundation::{
            GetLastError, ERROR_BROKEN_PIPE, ERROR_IO_PENDING, ERROR_MORE_DATA,
            ERROR_PIPE_NOT_CONNECTED, WAIT_OBJECT_0, WAIT_TIMEOUT,
        },
        Storage::FileSystem::ReadFile,
        System::{
            Threading::WaitForMultipleObjects,
            IO::{GetOverlappedResult, OVERLAPPED},
        },
    };

    if stop.load(Ordering::SeqCst) {
        return Ok(OverlappedReadOutcome::ServerStopping);
    }
    io_event.reset()?;
    let mut overlapped: OVERLAPPED = unsafe { std::mem::zeroed() };
    overlapped.hEvent = io_event.raw();
    let mut bytes_read = 0u32;
    let ok = unsafe {
        ReadFile(
            pipe,
            buffer.as_mut_ptr(),
            buffer.len() as u32,
            &mut bytes_read,
            &mut overlapped,
        )
    };
    if ok != 0 {
        return Ok(if bytes_read == 0 {
            OverlappedReadOutcome::Disconnected
        } else {
            OverlappedReadOutcome::Data(bytes_read as usize)
        });
    }

    let err = unsafe { GetLastError() };
    if err == ERROR_BROKEN_PIPE || err == ERROR_PIPE_NOT_CONNECTED {
        return Ok(OverlappedReadOutcome::Disconnected);
    }
    if err == ERROR_MORE_DATA && bytes_read > 0 {
        return Ok(OverlappedReadOutcome::MoreData(bytes_read as usize));
    }
    if err != ERROR_IO_PENDING {
        return Err(format!("ReadFile failed with {err}"));
    }

    let handles = [io_event.raw(), shutdown_event.raw()];
    let wait_result = unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, timeout_ms) };
    if wait_result == WAIT_OBJECT_0 {
        let mut transferred = 0u32;
        let completed = unsafe { GetOverlappedResult(pipe, &overlapped, &mut transferred, 0) };
        let completed_error = if completed == 0 {
            unsafe { GetLastError() }
        } else {
            0
        };
        if completed == 0
            && (completed_error == ERROR_BROKEN_PIPE || completed_error == ERROR_PIPE_NOT_CONNECTED)
        {
            return Ok(OverlappedReadOutcome::Disconnected);
        }
        return match pipe_read_chunk_status(completed, transferred, completed_error)? {
            PipeReadChunkStatus::Complete => Ok(OverlappedReadOutcome::Data(transferred as usize)),
            PipeReadChunkStatus::MoreData => {
                Ok(OverlappedReadOutcome::MoreData(transferred as usize))
            }
            PipeReadChunkStatus::Finished => Ok(OverlappedReadOutcome::Disconnected),
        };
    }

    cancel_and_drain_overlapped(pipe, &mut overlapped);
    if wait_result == WAIT_OBJECT_0 + 1 || stop.load(Ordering::SeqCst) {
        return Ok(OverlappedReadOutcome::ServerStopping);
    }
    if wait_result == WAIT_TIMEOUT {
        return Ok(OverlappedReadOutcome::TimedOut);
    }
    Err(format!(
        "WaitForMultipleObjects(ReadFile) failed with {wait_result}"
    ))
}

#[cfg(windows)]
fn serve_persistent_client(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    expected_token: &str,
    audio_lane_only: bool,
    io_event: &EventHandle,
    shutdown_event: &EventHandle,
    stop: &AtomicBool,
    read_buffer: &mut [u8],
    request: &mut Vec<u8>,
    pending_bytes: &mut Vec<u8>,
) -> Result<(), String> {
    use windows_sys::Win32::System::Threading::INFINITE;

    loop {
        if stop.load(Ordering::SeqCst) {
            return Ok(());
        }
        request.clear();
        let mut read_started: Option<Instant> = None;

        if !pending_bytes.is_empty() {
            if let Some(newline_at) = pending_bytes.iter().position(|byte| *byte == b'\n') {
                request.extend_from_slice(&pending_bytes[..newline_at]);
                pending_bytes.drain(..=newline_at);
            } else {
                request.extend_from_slice(pending_bytes);
                pending_bytes.clear();
                read_started = Some(Instant::now());
            }
        }

        if read_started.is_some() || request.is_empty() {
            // Only read when we don't already have a complete line extracted from pending_bytes.
            let mut have_line = !request.is_empty() && read_started.is_none();
            while !have_line {
                let timeout_ms = match read_started {
                    None => INFINITE,
                    Some(started) => {
                        let elapsed = started.elapsed();
                        let budget = Duration::from_millis(CLIENT_READ_TIMEOUT_MS);
                        if elapsed >= budget {
                            write_response_overlapped(
                                pipe,
                                &response_line(
                                    "",
                                    false,
                                    "readTimeout",
                                    "shell IPC client did not send a complete request in time",
                                    started,
                                    json!({}),
                                ),
                                io_event,
                                shutdown_event,
                                stop,
                                CLIENT_WRITE_TIMEOUT_MS as u32,
                            )?;
                            return Ok(());
                        }
                        (budget - elapsed).as_millis().clamp(1, u32::MAX as u128) as u32
                    }
                };

                match read_pipe_chunk_overlapped(
                    pipe,
                    read_buffer,
                    io_event,
                    shutdown_event,
                    stop,
                    timeout_ms,
                )? {
                    OverlappedReadOutcome::Disconnected | OverlappedReadOutcome::ServerStopping => {
                        return Ok(());
                    }
                    OverlappedReadOutcome::TimedOut => {
                        let started = read_started.unwrap_or_else(Instant::now);
                        write_response_overlapped(
                            pipe,
                            &response_line(
                                "",
                                false,
                                "readTimeout",
                                "shell IPC client did not send a complete request in time",
                                started,
                                json!({}),
                            ),
                            io_event,
                            shutdown_event,
                            stop,
                            CLIENT_WRITE_TIMEOUT_MS as u32,
                        )?;
                        return Ok(());
                    }
                    OverlappedReadOutcome::Data(bytes_read)
                    | OverlappedReadOutcome::MoreData(bytes_read) => {
                        if read_started.is_none() {
                            read_started = Some(Instant::now());
                        }
                        request.extend_from_slice(&read_buffer[..bytes_read]);
                        if request.len() > MAX_REQUEST_BYTES {
                            write_response_overlapped(
                                pipe,
                                &response_line(
                                    "",
                                    false,
                                    "payloadTooLarge",
                                    "shell IPC request exceeded size limit",
                                    Instant::now(),
                                    json!({}),
                                ),
                                io_event,
                                shutdown_event,
                                stop,
                                CLIENT_WRITE_TIMEOUT_MS as u32,
                            )?;
                            return Ok(());
                        }
                        if let Some(newline_at) = request.iter().position(|byte| *byte == b'\n') {
                            if newline_at + 1 < request.len() {
                                pending_bytes.extend_from_slice(&request[newline_at + 1..]);
                            }
                            request.truncate(newline_at);
                            have_line = true;
                        }
                    }
                }
            }
        }

        let raw = String::from_utf8_lossy(request);
        let trimmed = raw.trim();
        if trimmed.is_empty() || is_unsolicited_response_ack(trimmed) {
            continue;
        }

        let (response, delivery) =
            handle_shell_ipc_request_with_delivery(trimmed, expected_token, audio_lane_only);
        if let Err(err) = write_response_overlapped(
            pipe,
            &response,
            io_event,
            shutdown_event,
            stop,
            CLIENT_WRITE_TIMEOUT_MS as u32,
        ) {
            if let Some(resource) = delivery.and_then(|value| value.lifecycle_start) {
                let cleanup_succeeded = resource.cleanup();
                return Err(format!(
                    "{err}; lifecycle start cleanup_success={cleanup_succeeded}"
                ));
            }
            return Err(err);
        }

        if let Some(delivery) = delivery {
            if delivery.requires_ack() {
                let acknowledgement = wait_for_response_ack(
                    pipe,
                    io_event,
                    shutdown_event,
                    stop,
                    &delivery,
                    pending_bytes,
                );
                if !acknowledgement.was_acknowledged() {
                    if let Some(resource) = delivery.lifecycle_start {
                        let cleanup_succeeded = resource.cleanup();
                        return Err(format!(
                            "shell IPC lifecycle response acknowledgement failed: outcome={}; cleanup_success={cleanup_succeeded}",
                            acknowledgement.diagnostic_code()
                        ));
                    }
                    return Err(format!(
                        "shell IPC response acknowledgement failed: outcome={}",
                        acknowledgement.diagnostic_code()
                    ));
                }
            }
        }
    }
}

#[cfg(windows)]
fn wait_for_response_ack(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    io_event: &EventHandle,
    shutdown_event: &EventHandle,
    stop: &AtomicBool,
    delivery: &ResponseDelivery,
    pending_bytes: &mut Vec<u8>,
) -> ResponseAckOutcome {
    // Client disconnect is not proof of delivery: a Python ReadFile timeout also cancels and
    // closes the pipe. Commands that allocate a LifecycleStartResource wait for a bounded,
    // request-bound ACK using overlapped ReadFile + WaitForMultipleObjects.
    let deadline = Instant::now() + Duration::from_millis(CLIENT_RESPONSE_ACK_TIMEOUT_MS);
    let mut acknowledgement = Vec::<u8>::with_capacity(256);
    if !pending_bytes.is_empty() {
        acknowledgement.extend_from_slice(pending_bytes);
        pending_bytes.clear();
        if acknowledgement.len() > MAX_RESPONSE_ACK_BYTES {
            return ResponseAckOutcome::Invalid;
        }
        if let Some(newline_at) = acknowledgement.iter().position(|byte| *byte == b'\n') {
            let first_line = &acknowledgement[..newline_at];
            let raw = String::from_utf8_lossy(first_line);
            if newline_at + 1 < acknowledgement.len() {
                pending_bytes.extend_from_slice(&acknowledgement[newline_at + 1..]);
            }
            return if response_ack_matches(raw.as_ref(), delivery) {
                ResponseAckOutcome::Acknowledged
            } else {
                ResponseAckOutcome::Invalid
            };
        }
    }

    let mut buffer = [0u8; 256];
    loop {
        if stop.load(Ordering::SeqCst) {
            return ResponseAckOutcome::ServerStopping;
        }
        let now = Instant::now();
        if now >= deadline {
            return ResponseAckOutcome::TimedOut;
        }
        let remaining_ms = (deadline - now).as_millis().clamp(1, u32::MAX as u128) as u32;
        match read_pipe_chunk_overlapped(
            pipe,
            &mut buffer,
            io_event,
            shutdown_event,
            stop,
            remaining_ms,
        ) {
            Ok(OverlappedReadOutcome::Data(bytes_read))
            | Ok(OverlappedReadOutcome::MoreData(bytes_read)) => {
                acknowledgement.extend_from_slice(&buffer[..bytes_read]);
                if acknowledgement.len() > MAX_RESPONSE_ACK_BYTES {
                    return ResponseAckOutcome::Invalid;
                }
                if let Some(newline_at) = acknowledgement.iter().position(|byte| *byte == b'\n') {
                    let first_line = &acknowledgement[..newline_at];
                    let raw = String::from_utf8_lossy(first_line);
                    if newline_at + 1 < acknowledgement.len() {
                        pending_bytes.extend_from_slice(&acknowledgement[newline_at + 1..]);
                    }
                    return if response_ack_matches(raw.as_ref(), delivery) {
                        ResponseAckOutcome::Acknowledged
                    } else {
                        ResponseAckOutcome::Invalid
                    };
                }
            }
            Ok(OverlappedReadOutcome::Disconnected) | Err(_) => {
                return ResponseAckOutcome::Disconnected;
            }
            Ok(OverlappedReadOutcome::TimedOut) => return ResponseAckOutcome::TimedOut,
            Ok(OverlappedReadOutcome::ServerStopping) => {
                return ResponseAckOutcome::ServerStopping;
            }
        }
    }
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
fn write_response_overlapped(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    response: &str,
    io_event: &EventHandle,
    shutdown_event: &EventHandle,
    stop: &AtomicBool,
    timeout_ms: u32,
) -> Result<(), String> {
    use windows_sys::Win32::{
        Foundation::{GetLastError, ERROR_IO_PENDING, WAIT_OBJECT_0, WAIT_TIMEOUT},
        Storage::FileSystem::WriteFile,
        System::{
            Threading::WaitForMultipleObjects,
            IO::{GetOverlappedResult, OVERLAPPED},
        },
    };

    if stop.load(Ordering::SeqCst) {
        return Err("shell IPC server stopping during response write".to_string());
    }
    io_event.reset()?;
    let bytes = response.as_bytes();
    let mut overlapped: OVERLAPPED = unsafe { std::mem::zeroed() };
    overlapped.hEvent = io_event.raw();
    let mut written = 0u32;
    let ok = unsafe {
        WriteFile(
            pipe,
            bytes.as_ptr(),
            bytes.len() as u32,
            &mut written,
            &mut overlapped,
        )
    };
    if ok != 0 {
        if written as usize != bytes.len() {
            return Err("WriteFile returned a partial shell IPC response".to_string());
        }
        return Ok(());
    }

    let err = unsafe { GetLastError() };
    if err != ERROR_IO_PENDING {
        return Err(format!(
            "WriteFile failed for shell IPC response with {err}"
        ));
    }

    let handles = [io_event.raw(), shutdown_event.raw()];
    let wait_result = unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, timeout_ms) };
    if wait_result == WAIT_OBJECT_0 {
        let mut transferred = 0u32;
        if unsafe { GetOverlappedResult(pipe, &overlapped, &mut transferred, 0) } == 0 {
            return Err(format!(
                "WriteFile GetOverlappedResult failed with {}",
                unsafe { GetLastError() }
            ));
        }
        if transferred as usize != bytes.len() {
            return Err("WriteFile returned a partial shell IPC response".to_string());
        }
        return Ok(());
    }

    cancel_and_drain_overlapped(pipe, &mut overlapped);
    if wait_result == WAIT_TIMEOUT {
        return Err("WriteFile timed out for shell IPC response".to_string());
    }
    if wait_result == WAIT_OBJECT_0 + 1 || stop.load(Ordering::SeqCst) {
        return Err("shell IPC server stopping during response write".to_string());
    }
    Err(format!(
        "WaitForMultipleObjects(WriteFile) failed with {wait_result}"
    ))
}
