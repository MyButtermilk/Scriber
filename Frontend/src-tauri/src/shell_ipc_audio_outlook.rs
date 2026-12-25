#[cfg(windows)]
fn outlook_credential_store(payload: &Value) -> Result<Value, String> {
    use std::ptr::null_mut;
    use windows_sys::Win32::Security::Credentials::{
        CredWriteW, CREDENTIALW, CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC,
    };
    let refresh_token = payload
        .get("refreshToken")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if refresh_token.is_empty() || refresh_token.len() > 2400 || refresh_token.contains('\0') {
        return Err(
            "Outlook refresh token is missing or exceeds the Credential Manager limit".to_string(),
        );
    }
    let mut target: Vec<u16> = OUTLOOK_CREDENTIAL_TARGET
        .encode_utf16()
        .chain(Some(0))
        .collect();
    let mut username: Vec<u16> = "Scriber Outlook".encode_utf16().chain(Some(0)).collect();
    let mut blob = refresh_token.as_bytes().to_vec();
    let credential = CREDENTIALW {
        Type: CRED_TYPE_GENERIC,
        TargetName: target.as_mut_ptr(),
        CredentialBlobSize: blob.len() as u32,
        CredentialBlob: blob.as_mut_ptr(),
        Persist: CRED_PERSIST_LOCAL_MACHINE,
        UserName: username.as_mut_ptr(),
        Comment: null_mut(),
        Attributes: null_mut(),
        TargetAlias: null_mut(),
        ..Default::default()
    };
    let written = unsafe { CredWriteW(&credential, 0) };
    blob.fill(0);
    if written == 0 {
        return Err(format!(
            "Windows Credential Manager write failed: {}",
            unsafe { windows_sys::Win32::Foundation::GetLastError() }
        ));
    }
    Ok(json!({"stored": true, "targetHash": hash_sensitive_identifier(OUTLOOK_CREDENTIAL_TARGET)}))
}

#[cfg(not(windows))]
fn outlook_credential_store(_payload: &Value) -> Result<Value, String> {
    Err("Outlook Credential Manager storage is only supported on Windows".to_string())
}

#[cfg(windows)]
fn outlook_read_refresh_token() -> Result<String, String> {
    use std::{ptr::null_mut, slice};
    use windows_sys::Win32::Security::Credentials::{
        CredFree, CredReadW, CREDENTIALW, CRED_TYPE_GENERIC,
    };
    let target: Vec<u16> = OUTLOOK_CREDENTIAL_TARGET
        .encode_utf16()
        .chain(Some(0))
        .collect();
    let mut credential: *mut CREDENTIALW = null_mut();
    let found = unsafe { CredReadW(target.as_ptr(), CRED_TYPE_GENERIC, 0, &mut credential) };
    if found == 0 {
        let error = unsafe { windows_sys::Win32::Foundation::GetLastError() };
        if error == 1168 {
            return Err("Outlook is not connected".to_string());
        }
        return Err(format!("Windows Credential Manager read failed: {error}"));
    }
    let value = if credential.is_null() {
        Err("Stored Outlook credential is invalid".to_string())
    } else {
        unsafe {
            let item = &*credential;
            let size = item.CredentialBlobSize as usize;
            if size == 0 || item.CredentialBlob.is_null() {
                Err("Stored Outlook credential is invalid".to_string())
            } else {
                let bytes = slice::from_raw_parts(item.CredentialBlob, size);
                String::from_utf8(bytes.to_vec())
                    .map_err(|_| "Stored Outlook credential is invalid".to_string())
            }
        }
    };
    unsafe { CredFree(credential.cast()) };
    value
}

#[cfg(windows)]
fn outlook_token_request(payload: &Value, authorization_code: bool) -> Result<Value, String> {
    const SCOPES: &str = "User.Read Calendars.Read Calendars.Read.Shared offline_access";
    let client_id = payload
        .get("clientId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim();
    let Some(client_id) = crate::outlook_config::normalize_client_id(client_id) else {
        return Err("Outlook public client ID is missing or invalid".to_string());
    };
    let mut form = vec![("client_id", client_id), ("scope", SCOPES.to_string())];
    let mut consumed_refresh_token = None;
    if authorization_code {
        let code = payload
            .get("code")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let verifier = payload
            .get("codeVerifier")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let redirect_uri = payload
            .get("redirectUri")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if code.is_empty()
            || code.len() > 4096
            || verifier.len() < 43
            || verifier.len() > 128
            || !crate::outlook_config::is_valid_redirect_uri(redirect_uri)
        {
            return Err("Outlook authorization response is invalid".to_string());
        }
        form.extend([
            ("grant_type", "authorization_code".to_string()),
            ("code", code.to_string()),
            ("code_verifier", verifier.to_string()),
            ("redirect_uri", redirect_uri.to_string()),
        ]);
    } else {
        let refresh_token = outlook_read_refresh_token()?;
        form.extend([
            ("grant_type", "refresh_token".to_string()),
            ("refresh_token", refresh_token.clone()),
        ]);
        consumed_refresh_token = Some(refresh_token);
    }
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(20))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|_| "Outlook token client initialization failed".to_string())?;
    let response = client
        .post("https://login.microsoftonline.com/common/oauth2/v2.0/token")
        .form(&form)
        .send()
        .map_err(|error| {
            format!(
                "Outlook token request failed: {}",
                error.status().map(|v| v.as_u16()).unwrap_or(0)
            )
        })?;
    let status = response.status();
    let token: Value = response
        .json()
        .map_err(|_| "Outlook token response was invalid".to_string())?;
    if !status.is_success() {
        let code = token
            .get("error")
            .and_then(Value::as_str)
            .unwrap_or("token_request_failed");
        return Err(format!(
            "Outlook token endpoint rejected the request ({code})"
        ));
    }
    let access_token = token
        .get("access_token")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if access_token.is_empty() {
        return Err("Outlook token response omitted the access token".to_string());
    }
    if let Some(refresh_token) = token.get("refresh_token").and_then(Value::as_str) {
        outlook_credential_store(&json!({"refreshToken": refresh_token}))?;
    } else if authorization_code {
        return Err("Outlook authorization did not issue an offline refresh token".to_string());
    }
    if let Some(mut value) = consumed_refresh_token {
        unsafe {
            value.as_bytes_mut().fill(0);
        }
    }
    Ok(json!({
        "accessToken": access_token,
        "expiresIn": token.get("expires_in").and_then(Value::as_u64).unwrap_or(0),
        "scope": token.get("scope").and_then(Value::as_str).unwrap_or(SCOPES),
        "tokenType": token.get("token_type").and_then(Value::as_str).unwrap_or("Bearer"),
    }))
}

#[cfg(not(windows))]
fn outlook_token_request(_payload: &Value, _authorization_code: bool) -> Result<Value, String> {
    Err("Outlook token acquisition is only supported on Windows".to_string())
}

#[cfg(windows)]
fn outlook_credential_status() -> Result<Value, String> {
    match outlook_read_refresh_token() {
        Ok(_) => {}
        Err(reason) if reason == "Outlook is not connected" => {
            return Ok(json!({"connected": false, "credentialStored": false}));
        }
        Err(reason) => return Err(reason),
    }
    Ok(json!({
        "connected": true,
        "credentialStored": true,
        "targetHash": hash_sensitive_identifier(OUTLOOK_CREDENTIAL_TARGET),
    }))
}

#[cfg(not(windows))]
fn outlook_credential_status() -> Result<Value, String> {
    Ok(json!({"connected": false, "credentialStored": false, "reason": "unsupportedPlatform"}))
}

#[cfg(windows)]
fn outlook_credential_delete() -> Result<Value, String> {
    use windows_sys::Win32::Security::Credentials::{CredDeleteW, CRED_TYPE_GENERIC};
    let target: Vec<u16> = OUTLOOK_CREDENTIAL_TARGET
        .encode_utf16()
        .chain(Some(0))
        .collect();
    let deleted = unsafe { CredDeleteW(target.as_ptr(), CRED_TYPE_GENERIC, 0) };
    if deleted == 0 {
        let error = unsafe { windows_sys::Win32::Foundation::GetLastError() };
        if error != 1168 {
            return Err(format!("Windows Credential Manager delete failed: {error}"));
        }
    }
    Ok(json!({"deleted": true}))
}

#[cfg(not(windows))]
fn outlook_credential_delete() -> Result<Value, String> {
    Ok(json!({"deleted": true}))
}

#[cfg(windows)]
fn detect_meeting_context() -> Result<Value, String> {
    use windows::core::Interface;
    use windows::Win32::{
        Media::Audio::{
            eConsole, eRender, AudioSessionStateActive, IAudioSessionControl2,
            IAudioSessionManager2, IMMDeviceEnumerator, MMDeviceEnumerator,
        },
        System::Com::{
            CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_ALL, COINIT_MULTITHREADED,
        },
    };
    use windows_sys::Win32::{
        Foundation::CloseHandle,
        System::Threading::{
            OpenProcess, QueryFullProcessImageNameW, PROCESS_QUERY_LIMITED_INFORMATION,
        },
        UI::WindowsAndMessaging::{GetForegroundWindow, GetWindowTextW, GetWindowThreadProcessId},
    };

    fn process_family(pid: u32) -> String {
        if pid == 0 {
            return String::new();
        }
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if handle.is_null() {
            return String::new();
        }
        let mut buffer = vec![0u16; 1024];
        let mut len = buffer.len() as u32;
        let ok = unsafe { QueryFullProcessImageNameW(handle, 0, buffer.as_mut_ptr(), &mut len) };
        unsafe { CloseHandle(handle) };
        if ok == 0 || len == 0 {
            return String::new();
        }
        let path = String::from_utf16_lossy(&buffer[..len as usize]).to_ascii_lowercase();
        if path.ends_with("teams.exe") || path.contains("ms-teams") {
            "teams".to_string()
        } else if path.ends_with("zoom.exe") {
            "zoom".to_string()
        } else if path.ends_with("webex.exe") || path.contains("webexhost") {
            "webex".to_string()
        } else if path.ends_with("chrome.exe")
            || path.ends_with("msedge.exe")
            || path.ends_with("firefox.exe")
        {
            "browser".to_string()
        } else {
            String::new()
        }
    }

    let hwnd = unsafe { GetForegroundWindow() };
    if hwnd.is_null() {
        return Ok(json!({"detected": false, "reason": "noForegroundWindow"}));
    }
    let mut foreground_pid = 0u32;
    unsafe { GetWindowThreadProcessId(hwnd, &mut foreground_pid) };
    let mut title_buffer = [0u16; 512];
    let title_len = unsafe {
        GetWindowTextW(hwnd, title_buffer.as_mut_ptr(), title_buffer.len() as i32)
    }
    .max(0) as usize;
    let title = String::from_utf16_lossy(&title_buffer[..title_len]).to_ascii_lowercase();
    let foreground_family = process_family(foreground_pid);
    let label = if foreground_family == "teams" || title.contains("microsoft teams") {
        "Microsoft Teams"
    } else if foreground_family == "zoom" || title.contains("zoom meeting") {
        "Zoom"
    } else if foreground_family == "webex" || title.contains("webex") {
        "Webex"
    } else if foreground_family == "browser"
        && (title.contains("google meet") || title.contains("meet.google.com"))
    {
        "Google Meet"
    } else {
        ""
    };
    if label.is_empty() {
        return Ok(json!({
            "detected": false,
            "reason": "foregroundNotMeeting",
            "windowHash": hash_sensitive_identifier(&format!("{hwnd:p}")),
        }));
    }

    unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
        .ok()
        .map_err(|err| format!("COM initialization failed: {err}"))?;
    let render_result = (|| -> Result<bool, String> {
        let enumerator: IMMDeviceEnumerator =
            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                .map_err(|err| format!("MMDeviceEnumerator creation failed: {err}"))?;
        let device = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
            .map_err(|err| format!("default render endpoint unavailable: {err}"))?;
        let manager: IAudioSessionManager2 = unsafe { device.Activate(CLSCTX_ALL, None) }
            .map_err(|err| format!("audio session manager unavailable: {err}"))?;
        let sessions = unsafe { manager.GetSessionEnumerator() }
            .map_err(|err| format!("audio session enumeration unavailable: {err}"))?;
        let count = unsafe { sessions.GetCount() }
            .map_err(|err| format!("audio session count unavailable: {err}"))?;
        for index in 0..count {
            let control = unsafe { sessions.GetSession(index) }
                .map_err(|err| format!("audio session item unavailable: {err}"))?;
            if unsafe { control.GetState() }.ok() != Some(AudioSessionStateActive) {
                continue;
            }
            let Ok(control2) = control.cast::<IAudioSessionControl2>() else {
                continue;
            };
            let Ok(pid) = (unsafe { control2.GetProcessId() }) else {
                continue;
            };
            let family = process_family(pid);
            if pid == foreground_pid
                || (!foreground_family.is_empty() && family == foreground_family)
            {
                return Ok(true);
            }
        }
        Ok(false)
    })();
    unsafe { CoUninitialize() };
    let active_render_session = render_result?;
    Ok(json!({
        "detected": active_render_session,
        "candidate": true,
        "label": label,
        "source": "windowAndRenderSession",
        "activeRenderSession": active_render_session,
        "windowHash": hash_sensitive_identifier(&format!("{hwnd:p}")),
        "processHash": hash_sensitive_identifier(&foreground_pid.to_string()),
        "reason": if active_render_session { "meetingWindowWithActiveRender" } else { "meetingWindowWithoutActiveRender" },
    }))
}

#[cfg(not(windows))]
fn detect_meeting_context() -> Result<Value, String> {
    Ok(json!({"detected": false, "reason": "unsupportedPlatform"}))
}

fn start_meeting_audio(payload: &Value) -> Result<Value, ShellCommandError> {
    if !payload.is_object() {
        return Err(ShellCommandError::new(
            "invalidMeetingCapturePayload",
            "audioMeetingStart payload must be an object",
        ));
    }
    let meeting_id = payload
        .get("meetingId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim();
    if meeting_id.is_empty() || meeting_id.len() > 96 {
        return Err(ShellCommandError::new(
            "invalidMeetingId",
            "audioMeetingStart requires a bounded meetingId",
        ));
    }
    let request = json!({
        "sampleRate": 16_000,
        "channels": 1,
        "blockSize": 160,
        "devicePreference": "default",
        "prebufferMs": 0,
        "aecEnabled": payload.get("aecEnabled").and_then(Value::as_bool).unwrap_or(true),
        "aecDelayMs": payload.get("aecDelayMs").and_then(Value::as_i64).unwrap_or(80),
        "microphoneNativeEndpointIdHash": payload.get("microphoneNativeEndpointIdHash").and_then(Value::as_str).unwrap_or(""),
        "renderNativeEndpointIdHash": payload.get("renderNativeEndpointIdHash").and_then(Value::as_str).unwrap_or(""),
    });
    let result = call_audio_sidecar_command("meetingCaptureStart", request);
    if !result.success {
        return Err(ShellCommandError::new(
            "meetingCaptureFailed",
            result
                .fallback_reason
                .unwrap_or_else(|| "meeting capture failed".to_string()),
        ));
    }
    let meeting_capture_id = result
        .payload
        .get("meetingCaptureId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    if meeting_capture_id.is_empty() {
        return Err(ShellCommandError::new(
            "meetingCaptureMissingStream",
            "meeting capture did not return a meeting capture identifier",
        ));
    }
    let mut response = result.payload;
    response["captureId"] = json!(meeting_capture_id);
    response["aecRequested"] = json!(payload
        .get("aecEnabled")
        .and_then(Value::as_bool)
        .unwrap_or(true));
    Ok(response)
}

fn stop_meeting_audio(
    payload: &Value,
) -> Result<(Value, AudioSidecarCallResult), ShellCommandError> {
    let capture_id = payload
        .get("captureId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim();
    if capture_id.is_empty() || capture_id.len() > 96 {
        return Err(ShellCommandError::new(
            "invalidMeetingCaptureId",
            "meeting capture identifier is missing or invalid",
        ));
    }
    let result = call_audio_sidecar_command(
        "meetingCaptureStop",
        json!({"meetingCaptureId": capture_id}),
    );
    let response = meeting_audio_stop_shell_payload(capture_id, &result);
    Ok((response, result))
}

fn status_meeting_audio(
    payload: &Value,
) -> Result<(Value, AudioSidecarCallResult), ShellCommandError> {
    let capture_id = payload
        .get("captureId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim();
    if capture_id.is_empty() || capture_id.len() > 96 {
        return Err(ShellCommandError::new(
            "invalidMeetingCaptureId",
            "meeting capture identifier is missing or invalid",
        ));
    }
    let result = call_audio_sidecar_command(
        "meetingCaptureStatus",
        json!({"meetingCaptureId": capture_id}),
    );
    let response = meeting_audio_status_shell_payload(capture_id, &result);
    Ok((response, result))
}

fn meeting_audio_stop_shell_payload(capture_id: &str, result: &AudioSidecarCallResult) -> Value {
    let stopped = result.success
        && result
            .payload
            .get("stopped")
            .and_then(Value::as_bool)
            .unwrap_or(true);
    json!({
        "captureId": capture_id,
        "stopped": stopped,
        "sidecar": result.payload,
        "sidecarStatus": sidecar_status_payload(result),
    })
}

fn meeting_audio_status_shell_payload(capture_id: &str, result: &AudioSidecarCallResult) -> Value {
    let active = result
        .payload
        .get("active")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let sidecar_reason = result
        .payload
        .get("reason")
        .and_then(Value::as_str)
        .filter(|reason| !reason.trim().is_empty());
    let reason = if !result.success {
        sidecar_reason
            .or(result.error_code.as_deref())
            .unwrap_or("meetingCaptureStatusFailed")
    } else if active {
        "active"
    } else {
        sidecar_reason.unwrap_or("meetingCaptureSourceInactive")
    };
    json!({
        "captureId": capture_id,
        "active": active,
        "reason": reason,
        "sidecar": result.payload,
        "sidecarStatus": sidecar_status_payload(result),
    })
}

fn audio_capture_start_sidecar_payload(options: &AudioCaptureStartOptions) -> Value {
    json!({
        "sampleRate": options.sample_rate,
        "channels": options.channels,
        "blockSize": options.block_size,
        "devicePreference": options.device_preference,
        "portAudioLabel": options.port_audio_label,
        "nativeEndpointIdHash": options.native_endpoint_id_hash,
        "prebufferMs": options.prebuffer_ms,
        "prewarmId": options.prewarm_id,
        "providerReplayFixtureExactEnd": options.provider_replay_fixture_exact_end,
        "audioPreparation": options.audio_preparation,
        "frameProtocol": audio_frame_protocol_payload(),
    })
}

fn audio_sidecar_result_response_line(
    request_id: &str,
    started: Instant,
    payload: Value,
    result: &crate::audio_sidecar_client::AudioSidecarCallResult,
) -> String {
    response_line(
        request_id,
        result.success,
        result.error_code.as_deref().unwrap_or(""),
        result.fallback_reason.as_deref().unwrap_or(""),
        started,
        payload,
    )
}

fn audio_prewarm_start_sidecar_payload(options: &AudioCaptureStartOptions) -> Value {
    json!({
        "sampleRate": options.sample_rate,
        "channels": options.channels,
        "blockSize": options.block_size,
        "devicePreference": options.device_preference,
        "portAudioLabel": options.port_audio_label,
        "nativeEndpointIdHash": options.native_endpoint_id_hash,
        "prebufferMs": options.prebuffer_ms,
        "prewarmId": options.prewarm_id,
        "frameProtocol": audio_frame_protocol_payload(),
    })
}

fn audio_capture_shell_payload(
    options: &AudioCaptureStartOptions,
    sidecar_payload: Value,
    result: &crate::audio_sidecar_client::AudioSidecarCallResult,
) -> Value {
    let original_sidecar_payload = sidecar_payload.clone();
    let accepted_requested_format = original_sidecar_payload
        .get("requestedFormat")
        .filter(|value| value.is_object())
        .cloned();
    let mut payload = match sidecar_payload {
        Value::Object(map) => Value::Object(map),
        other => json!({
            "sidecarPayloadValue": other,
        }),
    };
    if let Some(object) = payload.as_object_mut() {
        object.insert("engine".to_string(), json!("rust-wasapi"));
        object.insert("available".to_string(), json!(result.success));
        object.insert(
            "requestedFormat".to_string(),
            accepted_requested_format.unwrap_or_else(|| {
                json!({
                    "sampleRate": options.sample_rate,
                    "channels": options.channels,
                    "blockSize": options.block_size,
                    "devicePreference": options.device_preference,
                    "portAudioLabel": options.port_audio_label,
                    "nativeEndpointIdHash": options.native_endpoint_id_hash,
                    "prebufferMs": options.prebuffer_ms,
                    "prewarmId": options.prewarm_id,
                    "providerReplayFixtureExactEnd": options.provider_replay_fixture_exact_end,
                })
            }),
        );
        object.insert("frameProtocol".to_string(), audio_frame_protocol_payload());
        object.insert("sidecar".to_string(), sidecar_status_payload(result));
        object.insert("sidecarPayload".to_string(), original_sidecar_payload);
    }
    payload
}

fn audio_prewarm_shell_payload(
    options: &AudioCaptureStartOptions,
    sidecar_payload: Value,
    result: &crate::audio_sidecar_client::AudioSidecarCallResult,
) -> Value {
    let mut diagnostic_sidecar_payload = sidecar_payload.clone();
    if let Some(object) = diagnostic_sidecar_payload.as_object_mut() {
        object.remove("captureArtifact");
        if let Some(preparation) = object
            .get_mut("audioPreparation")
            .and_then(Value::as_object_mut)
        {
            preparation.remove("artifact");
        }
    }
    let mut payload = match sidecar_payload {
        Value::Object(map) => Value::Object(map),
        other => json!({
            "sidecarPayloadValue": other,
        }),
    };
    if let Some(object) = payload.as_object_mut() {
        object.insert("engine".to_string(), json!("rust-wasapi"));
        object.insert("available".to_string(), json!(result.success));
        object.insert(
            "requestedFormat".to_string(),
            json!({
            "sampleRate": options.sample_rate,
            "channels": options.channels,
            "blockSize": options.block_size,
            "devicePreference": options.device_preference,
            "portAudioLabel": options.port_audio_label,
            "nativeEndpointIdHash": options.native_endpoint_id_hash,
            "prebufferMs": options.prebuffer_ms,
            "prewarmId": options.prewarm_id,
            }),
        );
        object.insert("frameProtocol".to_string(), audio_frame_protocol_payload());
        object.insert("sidecar".to_string(), sidecar_status_payload(result));
        object.insert("sidecarPayload".to_string(), diagnostic_sidecar_payload);
    }
    payload
}

fn audio_capture_stop_shell_payload(
    sidecar_payload: Value,
    result: &crate::audio_sidecar_client::AudioSidecarCallResult,
) -> Value {
    let mut diagnostic_sidecar_payload = sidecar_payload.clone();
    if let Some(object) = diagnostic_sidecar_payload.as_object_mut() {
        object.remove("captureArtifact");
        if let Some(preparation) = object
            .get_mut("audioPreparation")
            .and_then(Value::as_object_mut)
        {
            preparation.remove("artifact");
        }
    }
    let mut payload = match sidecar_payload {
        Value::Object(map) => Value::Object(map),
        other => json!({
            "sidecarPayloadValue": other,
        }),
    };
    if let Some(object) = payload.as_object_mut() {
        object.insert("engine".to_string(), json!("rust-wasapi"));
        object
            .entry("stopped".to_string())
            .or_insert_with(|| json!(false));
        object
            .entry("streamId".to_string())
            .or_insert_with(|| json!(""));
        object
            .entry("reason".to_string())
            .or_insert_with(|| json!("noRustAudioSidecar"));
        object.insert("sidecar".to_string(), sidecar_status_payload(result));
        object.insert("sidecarPayload".to_string(), diagnostic_sidecar_payload);
    }
    payload
}

fn audio_prewarm_stop_shell_payload(
    sidecar_payload: Value,
    result: &crate::audio_sidecar_client::AudioSidecarCallResult,
) -> Value {
    let original_sidecar_payload = sidecar_payload.clone();
    let mut payload = match sidecar_payload {
        Value::Object(map) => Value::Object(map),
        other => json!({
            "sidecarPayloadValue": other,
        }),
    };
    if let Some(object) = payload.as_object_mut() {
        object.insert("engine".to_string(), json!("rust-wasapi"));
        object
            .entry("stopped".to_string())
            .or_insert_with(|| json!(false));
        object
            .entry("prewarmId".to_string())
            .or_insert_with(|| json!(""));
        object
            .entry("reason".to_string())
            .or_insert_with(|| json!("noRustAudioSidecar"));
        object.insert("sidecar".to_string(), sidecar_status_payload(result));
        object.insert("sidecarPayload".to_string(), original_sidecar_payload);
    }
    payload
}

fn audio_prewarm_status_shell_payload(
    sidecar_payload: Value,
    result: &crate::audio_sidecar_client::AudioSidecarCallResult,
) -> Value {
    let original_sidecar_payload = sidecar_payload.clone();
    let mut payload = match sidecar_payload {
        Value::Object(map) => Value::Object(map),
        other => json!({
            "sidecarPayloadValue": other,
        }),
    };
    if let Some(object) = payload.as_object_mut() {
        object.insert("engine".to_string(), json!("rust-wasapi"));
        object
            .entry("active".to_string())
            .or_insert_with(|| json!(false));
        object
            .entry("prewarmId".to_string())
            .or_insert_with(|| json!(""));
        object
            .entry("reason".to_string())
            .or_insert_with(|| json!("noRustAudioSidecar"));
        object.insert("sidecar".to_string(), sidecar_status_payload(result));
        object.insert("sidecarPayload".to_string(), original_sidecar_payload);
    }
    payload
}

fn sidecar_status_payload(result: &crate::audio_sidecar_client::AudioSidecarCallResult) -> Value {
    json!({
        "executableAvailable": result.executable_available,
        "pathHash": result.executable_path_hash,
        "pid": result.pid,
        "errorCode": result.error_code,
        "fallbackReason": result.fallback_reason,
    })
}

fn audio_frame_protocol_payload() -> Value {
    json!({
        "magic": "SAF1",
        "version": AUDIO_FRAME_VERSION,
        "headerBytes": AUDIO_FRAME_HEADER_LEN,
        "sampleFormat": "pcm_i16_le",
        "zeroLengthEndOfStream": true,
    })
}

fn parse_audio_probe_options(
    payload: &Value,
) -> Result<PassiveAudioProbeOptions, ShellCommandError> {
    let Some(payload) = payload.as_object() else {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "audioProbe payload must be an object",
        ));
    };
    Ok(PassiveAudioProbeOptions {
        requested_sample_rate: optional_u64(payload, "sampleRate", 16_000, 192_000) as u32,
        requested_channels: optional_u64(payload, "channels", 1, 16) as u16,
        block_size: optional_u64(payload, "blockSize", 512, 16_384) as u32,
        device_preference: bounded_string(payload, "devicePreference", "default", 96),
        port_audio_label: bounded_string(payload, "portAudioLabel", "", 160),
        native_endpoint_id_hash: bounded_string(payload, "nativeEndpointIdHash", "", 64),
    })
}

fn parse_audio_capture_start_options(
    payload: &Value,
) -> Result<AudioCaptureStartOptions, ShellCommandError> {
    let Some(payload) = payload.as_object() else {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "audioCaptureStart payload must be an object",
        ));
    };
    let sample_rate = optional_u64(payload, "sampleRate", 16_000, 192_000) as u32;
    let channels = optional_u64(payload, "channels", 1, 16) as u16;
    let audio_preparation = match payload.get("audioPreparation") {
        None | Some(Value::Null) => Value::Null,
        Some(value) => crate::audio_codec::EncoderPlan::parse(value, sample_rate, channels)
            .map(|plan| plan.to_payload())
            .map_err(|error| ShellCommandError::new("unsupportedAudioPreparation", error.code()))?,
    };
    Ok(AudioCaptureStartOptions {
        sample_rate,
        channels,
        block_size: optional_u64(payload, "blockSize", 512, 16_384) as u32,
        device_preference: bounded_string(payload, "devicePreference", "default", 96),
        port_audio_label: bounded_string(payload, "portAudioLabel", "", 160),
        native_endpoint_id_hash: bounded_string(payload, "nativeEndpointIdHash", "", 64),
        // Cold process startup can spend several seconds importing the Python
        // transcription runtime. Keep this transport boundary aligned with the
        // audio sidecar's 6-second rolling-buffer contract so installed builds
        // do not silently truncate the capture-first prebuffer to two seconds.
        prebuffer_ms: optional_u64(payload, "prebufferMs", 0, 6_000) as u32,
        prewarm_id: bounded_string(payload, "prewarmId", "", 96),
        provider_replay_fixture_exact_end: strict_optional_bool(
            payload,
            "providerReplayFixtureExactEnd",
            false,
        )?,
        audio_preparation,
    })
}

fn parse_audio_capture_stop_payload(payload: &Value) -> Result<(String, bool), ShellCommandError> {
    let Some(payload) = payload.as_object() else {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "audioCaptureStop payload must be an object",
        ));
    };
    let stream_id = bounded_string(payload, "streamId", "", 96);
    let demote_to_prewarm = payload
        .get("demoteToPrewarm")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    Ok((stream_id, demote_to_prewarm))
}

fn parse_audio_capture_artifact_release_payload(
    payload: &Value,
) -> Result<String, ShellCommandError> {
    let Some(payload) = payload.as_object() else {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "audioCaptureArtifactRelease payload must be an object",
        ));
    };
    let lease_id = bounded_string(payload, "leaseId", "", 96);
    if lease_id.len() != 32 || !lease_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err(ShellCommandError::new(
            "invalidAudioCaptureArtifactLeaseId",
            "audioCaptureArtifactRelease requires a valid lease identifier",
        ));
    }
    Ok(lease_id.to_ascii_lowercase())
}

fn parse_audio_prewarm_stop_payload(payload: &Value) -> Result<String, ShellCommandError> {
    let Some(payload) = payload.as_object() else {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "audioPrewarmStop payload must be an object",
        ));
    };
    Ok(bounded_string(payload, "prewarmId", "", 96))
}

fn response_line(
    request_id: &str,
    success: bool,
    error_code: &str,
    fallback_reason: &str,
    started: Instant,
    payload: Value,
) -> String {
    let total_ms = started.elapsed().as_secs_f64() * 1000.0;
    let response = json!({
        "apiVersion": API_VERSION,
        "requestId": request_id,
        "success": success,
        "errorCode": if error_code.is_empty() { Value::Null } else { Value::String(error_code.to_string()) },
        "fallbackReason": if fallback_reason.is_empty() { Value::Null } else { Value::String(fallback_reason.to_string()) },
        "timingsMs": {
            "total": total_ms,
        },
        "payload": payload,
    });
    format!("{response}\n")
}

pub(crate) fn hash_sensitive_identifier(raw: &str) -> String {
    let mut hash = 0xcbf29ce484222325u64;
    for byte in raw.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{hash:016x}")
}

fn parse_inject_text_options(payload: &Value) -> Result<InjectTextOptions, ShellCommandError> {
    let Some(payload) = payload.as_object() else {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "injectText payload must be an object",
        ));
    };
    let text = payload
        .get("text")
        .and_then(Value::as_str)
        .ok_or_else(|| ShellCommandError::new("invalidPayload", "injectText requires text"))?
        .to_string();
    if text.len() > MAX_INJECT_TEXT_BYTES {
        return Err(ShellCommandError::new(
            "payloadTooLarge",
            "injectText text exceeded size limit",
        ));
    }
    if text.contains('\0') {
        return Err(ShellCommandError::new(
            "invalidPayload",
            "injectText rejects embedded NUL characters",
        ));
    }

    let dispatch = bounded_string(payload, "dispatch", "ctrlV", 32);
    if dispatch != "ctrlV" {
        return Err(ShellCommandError::new(
            "unsupportedDispatch",
            "injectText only supports ctrlV dispatch",
        ));
    }
    let pre_delay_mode = bounded_string(payload, "preDelayMode", "fixed", 32);
    if pre_delay_mode != "fixed" && pre_delay_mode != "auto" {
        return Err(ShellCommandError::new(
            "invalidPreDelayMode",
            "injectText preDelayMode must be fixed or auto",
        ));
    }

    Ok(InjectTextOptions {
        text,
        expected_foreground_title: bounded_string(payload, "expectedForegroundTitle", "", 512)
            .trim()
            .to_string(),
        restore_clipboard: optional_bool(payload, "restoreClipboard", true),
        restore_delay_ms: optional_u64(payload, "restoreDelayMs", DEFAULT_RESTORE_DELAY_MS, 30_000),
        pre_delay_ms: optional_u64(payload, "preDelayMs", 0, 5_000),
        pre_delay_mode,
        dispatch,
        max_clipboard_retries: optional_u64(
            payload,
            "maxClipboardRetries",
            u64::from(DEFAULT_CLIPBOARD_RETRIES),
            50,
        ) as u32,
        clipboard_retry_delay_ms: optional_u64(
            payload,
            "clipboardRetryDelayMs",
            DEFAULT_CLIPBOARD_RETRY_DELAY_MS,
            500,
        ),
        deadline_ms: optional_u64(payload, "deadlineMs", DEFAULT_INJECT_DEADLINE_MS, 30_000),
    })
}

fn optional_bool(
    payload: &serde_json::Map<String, Value>,
    field: &str,
    default_value: bool,
) -> bool {
    payload
        .get(field)
        .and_then(Value::as_bool)
        .unwrap_or(default_value)
}

fn strict_optional_bool(
    payload: &serde_json::Map<String, Value>,
    field: &str,
    default_value: bool,
) -> Result<bool, ShellCommandError> {
    match payload.get(field) {
        None => Ok(default_value),
        Some(Value::Bool(value)) => Ok(*value),
        Some(_) => Err(ShellCommandError::new(
            "invalidPayload",
            format!("{field} must be a boolean"),
        )),
    }
}

fn optional_u64(
    payload: &serde_json::Map<String, Value>,
    field: &str,
    default_value: u64,
    max_value: u64,
) -> u64 {
    payload
        .get(field)
        .and_then(Value::as_u64)
        .unwrap_or(default_value)
        .min(max_value)
}

fn bounded_string(
    payload: &serde_json::Map<String, Value>,
    field: &str,
    default_value: &str,
    max_len: usize,
) -> String {
    payload
        .get(field)
        .and_then(Value::as_str)
        .unwrap_or(default_value)
        .chars()
        .take(max_len)
        .collect()
}

#[cfg(windows)]
fn inject_text(payload: &Value) -> Result<Value, ShellCommandError> {
    let options = parse_inject_text_options(payload)?;
    let started = Instant::now();
    let mut markers: Vec<&'static str> = Vec::new();
    let foreground_title_before = foreground_title_for_policy();
    let pre_delay_ms = resolve_pre_delay_ms(&options, foreground_title_before.as_deref());
    let foreground_before = foreground_snapshot();
    if !foreground_title_matches_expected(&options, foreground_title_before.as_deref()) {
        return Err(foreground_target_mismatch_error(
            "before clipboard set",
            inject_response_payload(
                &options,
                &markers,
                pre_delay_ms,
                None,
                None,
                None,
                elapsed_ms(started),
                restore_status("notNeeded", None),
                &foreground_before,
                &foreground_before,
            ),
        ));
    }

    let clipboard_options = ClipboardOptions {
        retries: options.max_clipboard_retries,
        retry_delay: Duration::from_millis(options.clipboard_retry_delay_ms),
    };
    let (previous_clipboard, clipboard_read_ms) = if options.restore_clipboard {
        let read_started = Instant::now();
        match read_clipboard_snapshot(&clipboard_options) {
            Ok(snapshot) => (Some(snapshot), Some(elapsed_ms(read_started))),
            Err(err) => {
                let partial_payload = inject_response_payload(
                    &options,
                    &markers,
                    pre_delay_ms,
                    Some(elapsed_ms(read_started)),
                    None,
                    None,
                    elapsed_ms(started),
                    restore_status("clipboardReadFailed", Some(err.code)),
                    &foreground_before,
                    &foreground_before,
                );
                return Err(err.with_payload(partial_payload));
            }
        }
    } else {
        (None, None)
    };

    ensure_deadline_budget(&options, started, 25, "deadlineBeforeSet", || {
        inject_response_payload(
            &options,
            &markers,
            pre_delay_ms,
            clipboard_read_ms,
            None,
            None,
            elapsed_ms(started),
            restore_status("notNeeded", None),
            &foreground_before,
            &foreground_before,
        )
    })?;
    if !foreground_title_matches_expected(&options, foreground_title_for_policy().as_deref()) {
        return Err(foreground_target_mismatch_error(
            "before clipboard set",
            inject_response_payload(
                &options,
                &markers,
                pre_delay_ms,
                clipboard_read_ms,
                None,
                None,
                elapsed_ms(started),
                restore_status("notNeeded", None),
                &foreground_before,
                &foreground_snapshot(),
            ),
        ));
    }

    let set_started = Instant::now();
    let clipboard_sequence_after_set = set_clipboard_text(&options.text, &clipboard_options)?;
    let clipboard_set_ms = elapsed_ms(set_started);
    markers.push("clipboard_set");

    if pre_delay_ms > 0 {
        ensure_deadline_budget(
            &options,
            started,
            pre_delay_ms + 50,
            "deadlineBeforePaste",
            || {
                let restore = restore_clipboard_now(
                    previous_clipboard.as_ref(),
                    clipboard_sequence_after_set,
                    &clipboard_options,
                );
                inject_response_payload(
                    &options,
                    &markers,
                    pre_delay_ms,
                    clipboard_read_ms,
                    Some(clipboard_set_ms),
                    None,
                    elapsed_ms(started),
                    restore,
                    &foreground_before,
                    &foreground_snapshot(),
                )
            },
        )?;
    } else {
        ensure_deadline_budget(&options, started, 50, "deadlineBeforePaste", || {
            let restore = restore_clipboard_now(
                previous_clipboard.as_ref(),
                clipboard_sequence_after_set,
                &clipboard_options,
            );
            inject_response_payload(
                &options,
                &markers,
                pre_delay_ms,
                clipboard_read_ms,
                Some(clipboard_set_ms),
                None,
                elapsed_ms(started),
                restore,
                &foreground_before,
                &foreground_snapshot(),
            )
        })?;
    }

    if pre_delay_ms > 0 {
        thread::sleep(Duration::from_millis(pre_delay_ms));
    }

    ensure_deadline_budget(&options, started, 50, "deadlineBeforePaste", || {
        let restore = restore_clipboard_now(
            previous_clipboard.as_ref(),
            clipboard_sequence_after_set,
            &clipboard_options,
        );
        inject_response_payload(
            &options,
            &markers,
            pre_delay_ms,
            clipboard_read_ms,
            Some(clipboard_set_ms),
            None,
            elapsed_ms(started),
            restore,
            &foreground_before,
            &foreground_snapshot(),
        )
    })?;
    if !foreground_title_matches_expected(&options, foreground_title_for_policy().as_deref()) {
        let restore = restore_clipboard_now(
            previous_clipboard.as_ref(),
            clipboard_sequence_after_set,
            &clipboard_options,
        );
        return Err(foreground_target_mismatch_error(
            "before paste dispatch",
            inject_response_payload(
                &options,
                &markers,
                pre_delay_ms,
                clipboard_read_ms,
                Some(clipboard_set_ms),
                None,
                elapsed_ms(started),
                restore,
                &foreground_before,
                &foreground_snapshot(),
            ),
        ));
    }

    let paste_started = Instant::now();
    if let Err(err) = dispatch_ctrl_v() {
        let restore = restore_clipboard_now(
            previous_clipboard.as_ref(),
            clipboard_sequence_after_set,
            &clipboard_options,
        );
        let partial_payload = inject_response_payload(
            &options,
            &markers,
            pre_delay_ms,
            clipboard_read_ms,
            Some(clipboard_set_ms),
            Some(elapsed_ms(paste_started)),
            elapsed_ms(started),
            restore,
            &foreground_before,
            &foreground_snapshot(),
        );
        return Err(err.with_payload(partial_payload));
    }
    let paste_dispatch_ms = elapsed_ms(paste_started);
    markers.push("paste");
    let foreground_after = foreground_snapshot();

    let restore = if options.restore_clipboard {
        if let Some(previous_clipboard) = previous_clipboard {
            let restore =
                restore_status_with_snapshot("scheduled", None, Some(&previous_clipboard));
            schedule_clipboard_restore(
                previous_clipboard,
                clipboard_options,
                clipboard_sequence_after_set,
                options.restore_delay_ms,
            );
            restore
        } else {
            restore_status("previousClipboardUnavailable", None)
        }
    } else {
        restore_status("disabled", None)
    };

    Ok(inject_response_payload(
        &options,
        &markers,
        pre_delay_ms,
        clipboard_read_ms,
        Some(clipboard_set_ms),
        Some(paste_dispatch_ms),
        elapsed_ms(started),
        restore,
        &foreground_before,
        &foreground_after,
    ))
}
