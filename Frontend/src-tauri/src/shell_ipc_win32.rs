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
struct Win32Event(windows_sys::Win32::Foundation::HANDLE);

#[cfg(windows)]
unsafe impl Send for Win32Event {}

#[cfg(windows)]
unsafe impl Sync for Win32Event {}

#[cfg(windows)]
impl Win32Event {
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
        unsafe {
            let _ = windows_sys::Win32::System::Threading::SetEvent(self.0);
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
impl Drop for Win32Event {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                let _ = windows_sys::Win32::Foundation::CloseHandle(self.0);
            }
        }
    }
}

#[cfg(windows)]
struct WorkerSlotGate {
    limit: usize,
    active: Mutex<usize>,
    available: std::sync::Condvar,
}

#[cfg(windows)]
impl WorkerSlotGate {
    fn new(limit: usize) -> Self {
        Self {
            limit: limit.max(1),
            active: Mutex::new(0),
            available: std::sync::Condvar::new(),
        }
    }

    fn wait_for_slot(&self, stop: &AtomicBool) -> bool {
        let mut active = self
            .active
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        while *active >= self.limit && !stop.load(Ordering::SeqCst) {
            active = self
                .available
                .wait(active)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
        !stop.load(Ordering::SeqCst)
    }

    fn mark_busy(&self) {
        let mut active = self
            .active
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *active += 1;
    }

    fn release(&self) {
        let mut active = self
            .active
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *active = active.saturating_sub(1);
        self.available.notify_one();
    }

    fn notify_all(&self) {
        self.available.notify_all();
    }
}

#[cfg(windows)]
struct WorkerSlotGuard {
    gate: Arc<WorkerSlotGate>,
}

#[cfg(windows)]
impl WorkerSlotGuard {
    fn new(gate: Arc<WorkerSlotGate>) -> Self {
        Self { gate }
    }
}

#[cfg(windows)]
impl Drop for WorkerSlotGuard {
    fn drop(&mut self) {
        self.gate.release();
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

fn lifecycle_start_resource_from_values(
    request: &Value,
    response: &Value,
) -> Option<LifecycleStartResource> {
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

#[cfg(test)]
fn lifecycle_start_resource(
    request_raw: &str,
    response_raw: &str,
) -> Option<LifecycleStartResource> {
    let request: Value = serde_json::from_str(request_raw).ok()?;
    let response: Value = serde_json::from_str(response_raw.trim()).ok()?;
    lifecycle_start_resource_from_values(&request, &response)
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
        lifecycle_start: lifecycle_start_resource_from_values(&request, &response),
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
fn run_shell_ipc_server<L>(
    config: ShellIpcConfig,
    stop: Arc<AtomicBool>,
    shutdown_event: Arc<Win32Event>,
    worker_gate: Arc<WorkerSlotGate>,
    log: &mut L,
) where
    L: FnMut(String),
{
    use std::{ffi::OsStr, os::windows::ffi::OsStrExt, sync::mpsc};

    log(format!(
        "shell IPC server starting pipe_hash={}",
        config.pipe_name_hash()
    ));

    let accept_event = match Win32Event::new_manual_reset() {
        Ok(event) => event,
        Err(err) => {
            log(format!(
                "shell IPC server could not create accept event: {err}"
            ));
            log("shell IPC server stopped".to_string());
            return;
        }
    };
    let pipe_name_wide: Vec<u16> = OsStr::new(&config.pipe_name)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();

    let (job_tx, job_rx) = mpsc::sync_channel::<usize>(SHELL_IPC_CLIENT_WORKER_LIMIT);
    let shared_rx = Arc::new(Mutex::new(job_rx));
    let (log_tx, log_rx) = mpsc::channel::<String>();
    let mut workers = Vec::<JoinHandle<()>>::with_capacity(SHELL_IPC_CLIENT_WORKER_LIMIT);
    for worker_index in 0..SHELL_IPC_CLIENT_WORKER_LIMIT {
        let rx = Arc::clone(&shared_rx);
        let expected_token = config.token.clone();
        let stop_for_worker = Arc::clone(&stop);
        let shutdown_for_worker = Arc::clone(&shutdown_event);
        let gate_for_worker = Arc::clone(&worker_gate);
        let log_tx_for_worker = log_tx.clone();
        match thread::Builder::new()
            .name(format!("shell-ipc-worker-{worker_index}"))
            .spawn(move || {
                let io_event = match Win32Event::new_manual_reset() {
                    Ok(event) => event,
                    Err(err) => {
                        let _ = log_tx_for_worker.send(format!(
                            "shell IPC worker could not create I/O event: {err}"
                        ));
                        return;
                    }
                };
                loop {
                    let received = {
                        let guard = rx.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
                        guard.recv()
                    };
                    let Ok(pipe_value) = received else {
                        break;
                    };
                    let _slot_guard = WorkerSlotGuard::new(Arc::clone(&gate_for_worker));
                    let pipe = pipe_value as windows_sys::Win32::Foundation::HANDLE;
                    let _pipe_guard = ConnectedPipeGuard::new(pipe);
                    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        serve_connected_client(
                            pipe,
                            &expected_token,
                            &io_event,
                            &shutdown_for_worker,
                            &stop_for_worker,
                        )
                    })) {
                        Ok(Ok(())) => {}
                        Ok(Err(err)) => {
                            let _ =
                                log_tx_for_worker.send(format!("shell IPC request failed: {err}"));
                        }
                        Err(_) => {
                            let _ = log_tx_for_worker
                                .send("shell IPC client worker panicked".to_string());
                        }
                    }
                }
            }) {
            Ok(worker) => workers.push(worker),
            Err(err) => log(format!("shell IPC client worker could not start: {err}")),
        }
    }

    if workers.is_empty() {
        log("shell IPC server could not start any client workers".to_string());
        log("shell IPC server stopped".to_string());
        return;
    }

    while !stop.load(Ordering::SeqCst) {
        while let Ok(message) = log_rx.try_recv() {
            log(message);
        }
        if !worker_gate.wait_for_slot(&stop) {
            break;
        }

        match accept_shell_ipc_client(&pipe_name_wide, &accept_event, &shutdown_event) {
            Ok(Some(pipe)) => {
                if stop.load(Ordering::SeqCst) {
                    disconnect_and_close_pipe(pipe);
                    break;
                }
                worker_gate.mark_busy();
                if job_tx.send(pipe as usize).is_err() {
                    worker_gate.release();
                    disconnect_and_close_pipe(pipe);
                    break;
                }
            }
            Ok(None) => break,
            Err(err) => {
                if !stop.load(Ordering::SeqCst) {
                    log(format!("shell IPC request failed: {err}"));
                }
            }
        }
    }

    shutdown_event.set();
    drop(job_tx);
    drop(log_tx);

    let shutdown_deadline = Instant::now() + Duration::from_millis(SHELL_IPC_SHUTDOWN_GRACE_MS);
    while !workers.is_empty() && Instant::now() < shutdown_deadline {
        let mut index = 0usize;
        while index < workers.len() {
            if workers[index].is_finished() {
                let worker = workers.swap_remove(index);
                let _ = worker.join();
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
    let mut index = 0usize;
    while index < workers.len() {
        if workers[index].is_finished() {
            let worker = workers.swap_remove(index);
            let _ = worker.join();
        } else {
            index += 1;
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
fn cancel_and_drain_overlapped(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    overlapped: &windows_sys::Win32::System::IO::OVERLAPPED,
) {
    use windows_sys::Win32::System::IO::{CancelIoEx, GetOverlappedResult};

    unsafe {
        let _ = CancelIoEx(pipe, overlapped);
        let mut transferred = 0u32;
        let _ = GetOverlappedResult(pipe, overlapped, &mut transferred, 1);
    }
}

#[cfg(windows)]
fn accept_shell_ipc_client(
    pipe_name_wide: &[u16],
    accept_event: &Win32Event,
    shutdown_event: &Win32Event,
) -> Result<Option<windows_sys::Win32::Foundation::HANDLE>, String> {
    use windows_sys::Win32::{
        Foundation::{
            CloseHandle, GetLastError, ERROR_IO_PENDING, ERROR_PIPE_CONNECTED, HANDLE,
            INVALID_HANDLE_VALUE, WAIT_OBJECT_0,
        },
        Storage::FileSystem::{FILE_FLAG_OVERLAPPED, PIPE_ACCESS_DUPLEX},
        System::{
            Pipes::{
                ConnectNamedPipe, CreateNamedPipeW, PIPE_READMODE_MESSAGE,
                PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_MESSAGE, PIPE_WAIT,
            },
            Threading::{WaitForMultipleObjects, INFINITE},
            IO::{GetOverlappedResult, OVERLAPPED},
        },
    };

    let security_attributes = cached_shell_ipc_security_attributes()?;
    let pipe: HANDLE = unsafe {
        CreateNamedPipeW(
            pipe_name_wide.as_ptr(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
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

    if let Err(err) = accept_event.reset() {
        unsafe {
            CloseHandle(pipe);
        }
        return Err(err);
    }
    let mut overlapped = OVERLAPPED {
        hEvent: accept_event.raw(),
        ..Default::default()
    };
    let connected = unsafe { ConnectNamedPipe(pipe, &mut overlapped) } != 0;
    if connected {
        return Ok(Some(pipe));
    }

    let err = unsafe { GetLastError() };
    if err == ERROR_PIPE_CONNECTED {
        return Ok(Some(pipe));
    }
    if err != ERROR_IO_PENDING {
        unsafe {
            CloseHandle(pipe);
        }
        return Err(format!("ConnectNamedPipe failed with {err}"));
    }

    let wait_handles = [accept_event.raw(), shutdown_event.raw()];
    let wait_result = unsafe { WaitForMultipleObjects(2, wait_handles.as_ptr(), 0, INFINITE) };
    match wait_result {
        WAIT_OBJECT_0 => {
            let mut transferred = 0u32;
            let ok = unsafe { GetOverlappedResult(pipe, &overlapped, &mut transferred, 0) };
            if ok != 0 {
                Ok(Some(pipe))
            } else {
                let gor_err = unsafe { GetLastError() };
                unsafe {
                    CloseHandle(pipe);
                }
                Err(format!("ConnectNamedPipe completion failed with {gor_err}"))
            }
        }
        value if value == WAIT_OBJECT_0 + 1 => {
            cancel_and_drain_overlapped(pipe, &overlapped);
            unsafe {
                CloseHandle(pipe);
            }
            Ok(None)
        }
        _ => {
            let wait_err = unsafe { GetLastError() };
            cancel_and_drain_overlapped(pipe, &overlapped);
            unsafe {
                CloseHandle(pipe);
            }
            Err(format!(
                "WaitForMultipleObjects(accept) failed with {wait_err}"
            ))
        }
    }
}

#[cfg(windows)]
fn serve_connected_client(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    expected_token: &str,
    io_event: &Win32Event,
    shutdown_event: &Win32Event,
    stop: &AtomicBool,
) -> Result<(), String> {
    match handle_connected_client(pipe, expected_token, io_event, shutdown_event, stop) {
        Ok(ClientServiceOutcome::ResponseWritten {
            delivery: Some(delivery),
        }) if delivery.lifecycle_start.is_some() => {
            let acknowledgement =
                wait_for_response_ack(pipe, io_event, shutdown_event, stop, &delivery);
            if acknowledgement.was_acknowledged() {
                Ok(())
            } else if let Some(resource) = delivery.lifecycle_start {
                let cleanup_succeeded = resource.cleanup();
                Err(format!(
                    "shell IPC lifecycle response acknowledgement failed: outcome={}; cleanup_success={cleanup_succeeded}",
                    acknowledgement.diagnostic_code()
                ))
            } else {
                Ok(())
            }
        }
        Ok(ClientServiceOutcome::ResponseWritten { .. }) => Ok(()),
        Ok(ClientServiceOutcome::ClosedWithoutResponse) => Ok(()),
        Err(err) => Err(err),
    }
}

#[cfg(windows)]
enum OverlappedReadOutcome {
    Data(usize),
    Disconnected,
    TimedOut,
    ServerStopping,
}

#[cfg(windows)]
fn read_pipe_chunk_overlapped(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    buffer: &mut [u8],
    io_event: &Win32Event,
    shutdown_event: &Win32Event,
    stop: &AtomicBool,
    deadline: Instant,
) -> Result<OverlappedReadOutcome, String> {
    use windows_sys::Win32::{
        Foundation::{
            GetLastError, ERROR_BROKEN_PIPE, ERROR_IO_PENDING, ERROR_OPERATION_ABORTED,
            WAIT_OBJECT_0, WAIT_TIMEOUT,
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
    let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
        return Ok(OverlappedReadOutcome::TimedOut);
    };
    let wait_ms = remaining.as_millis().clamp(1, u32::MAX as u128 - 1) as u32;

    io_event.reset()?;
    let mut overlapped = OVERLAPPED {
        hEvent: io_event.raw(),
        ..Default::default()
    };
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
        return match pipe_read_chunk_status(ok, bytes_read, 0)? {
            PipeReadChunkStatus::Finished => Ok(OverlappedReadOutcome::Disconnected),
            PipeReadChunkStatus::Complete | PipeReadChunkStatus::MoreData => {
                Ok(OverlappedReadOutcome::Data(bytes_read as usize))
            }
        };
    }

    let read_error = unsafe { GetLastError() };
    if read_error == ERROR_BROKEN_PIPE {
        return Ok(OverlappedReadOutcome::Disconnected);
    }
    if read_error != ERROR_IO_PENDING {
        if read_error == windows_sys::Win32::Foundation::ERROR_MORE_DATA && bytes_read == 0 {
            let _ = unsafe { GetOverlappedResult(pipe, &overlapped, &mut bytes_read, 0) };
        }
        return match pipe_read_chunk_status(ok, bytes_read, read_error)? {
            PipeReadChunkStatus::Finished => Ok(OverlappedReadOutcome::Disconnected),
            PipeReadChunkStatus::Complete | PipeReadChunkStatus::MoreData => {
                Ok(OverlappedReadOutcome::Data(bytes_read as usize))
            }
        };
    }

    let wait_handles = [io_event.raw(), shutdown_event.raw()];
    let wait_result = unsafe { WaitForMultipleObjects(2, wait_handles.as_ptr(), 0, wait_ms) };
    match wait_result {
        WAIT_OBJECT_0 => {
            let mut transferred = 0u32;
            let gor_ok = unsafe { GetOverlappedResult(pipe, &overlapped, &mut transferred, 0) };
            let gor_error = if gor_ok == 0 {
                unsafe { GetLastError() }
            } else {
                0
            };
            if gor_ok == 0
                && (gor_error == ERROR_BROKEN_PIPE || gor_error == ERROR_OPERATION_ABORTED)
            {
                return Ok(OverlappedReadOutcome::Disconnected);
            }
            match pipe_read_chunk_status(gor_ok, transferred, gor_error)? {
                PipeReadChunkStatus::Finished => Ok(OverlappedReadOutcome::Disconnected),
                PipeReadChunkStatus::Complete | PipeReadChunkStatus::MoreData => {
                    Ok(OverlappedReadOutcome::Data(transferred as usize))
                }
            }
        }
        value if value == WAIT_OBJECT_0 + 1 => {
            cancel_and_drain_overlapped(pipe, &overlapped);
            Ok(OverlappedReadOutcome::ServerStopping)
        }
        WAIT_TIMEOUT => {
            cancel_and_drain_overlapped(pipe, &overlapped);
            Ok(OverlappedReadOutcome::TimedOut)
        }
        _ => {
            let wait_err = unsafe { GetLastError() };
            cancel_and_drain_overlapped(pipe, &overlapped);
            Err(format!(
                "WaitForMultipleObjects(read) failed with {wait_err}"
            ))
        }
    }
}

#[cfg(windows)]
fn wait_for_response_ack(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    io_event: &Win32Event,
    shutdown_event: &Win32Event,
    stop: &AtomicBool,
    delivery: &ResponseDelivery,
) -> ResponseAckOutcome {
    // Client disconnect is not proof of delivery: a Python ReadFile timeout also cancels and
    // closes the pipe. Successful audio lifecycle starts therefore wait for a bounded,
    // request-bound ACK using overlapped I/O before releasing cleanup ownership.
    let deadline = Instant::now() + Duration::from_millis(CLIENT_RESPONSE_ACK_TIMEOUT_MS);
    let mut acknowledgement = Vec::<u8>::new();
    let mut buffer = [0u8; 256];
    loop {
        match read_pipe_chunk_overlapped(
            pipe,
            &mut buffer,
            io_event,
            shutdown_event,
            stop,
            deadline,
        ) {
            Ok(OverlappedReadOutcome::ServerStopping) => return ResponseAckOutcome::ServerStopping,
            Ok(OverlappedReadOutcome::TimedOut) => return ResponseAckOutcome::TimedOut,
            Ok(OverlappedReadOutcome::Disconnected) | Err(_) => {
                return ResponseAckOutcome::Disconnected
            }
            Ok(OverlappedReadOutcome::Data(bytes_read)) => {
                acknowledgement.extend_from_slice(&buffer[..bytes_read]);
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
#[derive(Debug, Clone, PartialEq, Eq)]
enum ClientServiceOutcome {
    ResponseWritten { delivery: Option<ResponseDelivery> },
    ClosedWithoutResponse,
}

#[cfg(windows)]
fn handle_connected_client(
    pipe: windows_sys::Win32::Foundation::HANDLE,
    expected_token: &str,
    io_event: &Win32Event,
    shutdown_event: &Win32Event,
    stop: &AtomicBool,
) -> Result<ClientServiceOutcome, String> {
    let mut request = Vec::<u8>::new();
    let mut buffer = [0u8; 4096];
    let read_started = Instant::now();
    let deadline = read_started + Duration::from_millis(CLIENT_READ_TIMEOUT_MS);
    loop {
        match read_pipe_chunk_overlapped(
            pipe,
            &mut buffer,
            io_event,
            shutdown_event,
            stop,
            deadline,
        )? {
            OverlappedReadOutcome::ServerStopping | OverlappedReadOutcome::Disconnected => {
                return Ok(ClientServiceOutcome::ClosedWithoutResponse);
            }
            OverlappedReadOutcome::TimedOut => {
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
                    io_event,
                    shutdown_event,
                )
                .map(|_| ClientServiceOutcome::ResponseWritten { delivery: None });
            }
            OverlappedReadOutcome::Data(bytes_read) => {
                request.extend_from_slice(&buffer[..bytes_read]);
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
                        io_event,
                        shutdown_event,
                    )
                    .map(|_| ClientServiceOutcome::ResponseWritten { delivery: None });
                }
                if request.contains(&b'\n') {
                    break;
                }
            }
        }
    }

    let first_line = request
        .split(|byte| *byte == b'\n')
        .next()
        .unwrap_or_default();
    let raw = String::from_utf8_lossy(first_line);
    let response = handle_shell_ipc_request(raw.trim(), expected_token);
    let delivery = response_delivery(raw.trim(), &response);
    match write_response(pipe, &response, io_event, shutdown_event) {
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
    io_event: &Win32Event,
    shutdown_event: &Win32Event,
) -> Result<(), String> {
    use windows_sys::Win32::{
        Foundation::{GetLastError, ERROR_IO_PENDING, WAIT_OBJECT_0},
        Storage::FileSystem::WriteFile,
        System::{
            Threading::WaitForMultipleObjects,
            IO::{GetOverlappedResult, OVERLAPPED},
        },
    };

    io_event.reset()?;
    let bytes = response.as_bytes();
    let mut overlapped = OVERLAPPED {
        hEvent: io_event.raw(),
        ..Default::default()
    };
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
    if ok == 0 {
        let err = unsafe { GetLastError() };
        if err != ERROR_IO_PENDING {
            return Err(format!(
                "WriteFile failed for shell IPC response with {err}"
            ));
        }
        let wait_handles = [io_event.raw(), shutdown_event.raw()];
        let wait_result = unsafe {
            WaitForMultipleObjects(2, wait_handles.as_ptr(), 0, CLIENT_READ_TIMEOUT_MS as u32)
        };
        if wait_result != WAIT_OBJECT_0 {
            cancel_and_drain_overlapped(pipe, &overlapped);
            return Err("WriteFile failed for shell IPC response".to_string());
        }
        let gor_ok = unsafe { GetOverlappedResult(pipe, &overlapped, &mut written, 0) };
        if gor_ok == 0 {
            return Err(format!(
                "WriteFile completion failed for shell IPC response with {}",
                unsafe { GetLastError() }
            ));
        }
    }
    if written as usize != bytes.len() {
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
