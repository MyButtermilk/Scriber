fn stop_audio_sidecar_capture(payload: Value) -> AudioSidecarCallResult {
    let artifact_handoff_requested = payload
        .get("artifactHandoff")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let demote_to_prewarm = payload
        .get("demoteToPrewarm")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let stream_id = payload
        .get("streamId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if stream_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "streamId": "",
                "reason": "missingStreamId",
            }),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_sidecars();
    let Some(mut sidecar) = sessions.remove(&stream_id) else {
        if let Some(result) = cached_capture_stop_result(&stream_id) {
            return result;
        }
        let executable_available = audio_sidecar_executable_available();
        let reason = if executable_available {
            "noActiveCapture"
        } else {
            "noRustAudioSidecar"
        };
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "streamId": stream_id,
                "reason": reason,
            }),
            executable_available,
            executable_path_hash: None,
            pid: None,
        };
    };
    drop(sessions);

    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(
        &request_id,
        "captureStop",
        json!({
            "streamId": stream_id,
            "demoteToPrewarm": demote_to_prewarm,
        }),
    );
    let path_hash = sidecar.path_hash.clone();
    let pid = Some(sidecar.pid);
    let artifact_lease = sidecar.capture_artifact_lease.take();
    if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        let result = unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
                "streamId": stream_id,
                "stopped": false,
            }),
            path_hash,
            pid,
        );
        if let Some(lease) = artifact_lease {
            let _ = cleanup_or_retain_capture_artifact_lease(lease);
        }
        cache_capture_stop_result(&stream_id, &result);
        return result;
    }

    let mut result = match read_sidecar_response_line(&sidecar.response_rx) {
        Ok(line) => parse_sidecar_response(&line, &request_id, path_hash.clone(), pid),
        Err(result) => with_process_identity(result, path_hash.clone(), pid),
    };
    let demoted_prewarm_id = if demote_to_prewarm
        && result.success
        && result
            .payload
            .get("demotedToPrewarm")
            .and_then(Value::as_bool)
            == Some(true)
    {
        result
            .payload
            .get("prewarmId")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|id| !id.is_empty() && id.len() <= 96)
            .map(str::to_string)
    } else {
        None
    };
    if let Some(new_prewarm_id) = demoted_prewarm_id {
        if let Some(object) = result.payload.as_object_mut() {
            object.insert(
                "sidecarUptimeMs".to_string(),
                json!(sidecar
                    .started_at
                    .elapsed()
                    .as_millis()
                    .min(u128::from(u64::MAX)) as u64),
            );
            object.insert("sidecarPid".to_string(), json!(sidecar.pid));
            object.insert("sidecarPathHash".to_string(), json!(path_hash));
        }
        let replaced = {
            let mut prewarms = lock_active_audio_prewarm_sidecars();
            let replaced: Vec<(String, ActiveAudioSidecar)> = prewarms.drain().collect();
            prewarms.insert(new_prewarm_id.clone(), sidecar);
            replaced
        };
        for (old_prewarm_id, mut old_sidecar) in replaced {
            stop_prewarm_sidecar_process(
                &old_prewarm_id,
                &mut old_sidecar,
                "demotedCaptureReplacedActivePrewarm",
            );
        }
        finalize_capture_artifact_handoff(&mut result, artifact_lease, artifact_handoff_requested);
        cache_capture_stop_result(&stream_id, &result);
        return result;
    }
    let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
    let exit = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    if let Some(object) = result.payload.as_object_mut() {
        object.insert(
            "sidecarUptimeMs".to_string(),
            json!(sidecar
                .started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u64::MAX)) as u64),
        );
        object.insert(
            "exitStatus".to_string(),
            json!(exit.status.as_ref().and_then(|value| value.code())),
        );
        insert_sidecar_exit_info_fields(object, &exit);
        object.insert("sidecarPid".to_string(), json!(sidecar.pid));
        object.insert("sidecarPathHash".to_string(), json!(path_hash));
    }
    finalize_capture_artifact_handoff(&mut result, artifact_lease, artifact_handoff_requested);
    cache_capture_stop_result(&stream_id, &result);
    schedule_standby_audio_sidecar_refill(Duration::ZERO);
    result
}

fn validate_capture_artifact(
    result: &AudioSidecarCallResult,
    lease: &CaptureArtifactLease,
) -> Option<Value> {
    if !result.success || !capture_artifact_path_is_owned(&lease.path) {
        return None;
    }
    let preparation = result.payload.get("audioPreparation")?.as_object()?;
    if preparation.get("state").and_then(Value::as_str) != Some("ready")
        || preparation.get("artifactExposed").and_then(Value::as_bool) != Some(true)
    {
        return None;
    }
    let plan = preparation.get("plan")?;
    if plan != &lease.plan.to_payload() {
        return None;
    }
    let artifact = preparation.get("artifact")?.as_object()?;
    if artifact.get("schemaVersion").and_then(Value::as_str) != Some("1")
        || artifact.get("leaseId").and_then(Value::as_str) != Some(lease.lease_id.as_str())
        || artifact.get("path").and_then(Value::as_str)
            != Some(lease.path.to_string_lossy().as_ref())
        || artifact.get("format").and_then(Value::as_str) != Some("wav_pcm16")
        || artifact.get("contentType").and_then(Value::as_str) != Some("audio/wav")
        || artifact.get("owner").and_then(Value::as_str) != Some("tauriShellPendingHandoff")
        || artifact.get("cleanupCommand").and_then(Value::as_str)
            != Some("audioCaptureArtifactRelease")
    {
        return None;
    }
    let byte_length = artifact.get("byteLength")?.as_u64()?;
    let pcm_bytes = artifact.get("pcmBytes")?.as_u64()?;
    let sample_rate = artifact.get("sampleRate")?.as_u64()?;
    let channels = artifact.get("channels")?.as_u64()?;
    let bits_per_sample = artifact.get("bitsPerSample")?.as_u64()?;
    if byte_length != pcm_bytes.saturating_add(44) || byte_length > 64 * 1024 * 1024 + 44 {
        return None;
    }
    if !(8_000..=192_000).contains(&sample_rate)
        || !(1..=16).contains(&channels)
        || bits_per_sample != 16
    {
        return None;
    }
    if sample_rate != u64::from(lease.plan.sample_rate)
        || channels != u64::from(lease.plan.channels)
        || bits_per_sample != u64::from(lease.plan.bits_per_sample)
        || pcm_bytes > lease.plan.max_pcm_bytes
    {
        return None;
    }
    let block_align = channels.checked_mul(2)?;
    let byte_rate = sample_rate.checked_mul(block_align)?;
    if !pcm_bytes.is_multiple_of(block_align) {
        return None;
    }
    let mut file = fs::File::open(&lease.path).ok()?;
    let metadata = file.metadata().ok()?;
    if metadata.len() != byte_length {
        return None;
    }
    let mut header = [0_u8; 44];
    file.read_exact(&mut header).ok()?;
    if &header[0..4] != b"RIFF"
        || &header[8..12] != b"WAVE"
        || &header[12..16] != b"fmt "
        || u32::from_le_bytes(header[16..20].try_into().ok()?) != 16
        || u16::from_le_bytes(header[20..22].try_into().ok()?) != 1
        || u16::from_le_bytes(header[22..24].try_into().ok()?) as u64 != channels
        || u32::from_le_bytes(header[24..28].try_into().ok()?) as u64 != sample_rate
        || u32::from_le_bytes(header[28..32].try_into().ok()?) as u64 != byte_rate
        || u16::from_le_bytes(header[32..34].try_into().ok()?) as u64 != block_align
        || u16::from_le_bytes(header[34..36].try_into().ok()?) as u64 != bits_per_sample
        || &header[36..40] != b"data"
        || u32::from_le_bytes(header[4..8].try_into().ok()?) as u64 != pcm_bytes + 36
        || u32::from_le_bytes(header[40..44].try_into().ok()?) as u64 != pcm_bytes
    {
        return None;
    }
    Some(json!({
        "schemaVersion": "1",
        "leaseId": lease.lease_id,
        "path": lease.path,
        "format": "wav_pcm16",
        "contentType": "audio/wav",
        "byteLength": byte_length,
        "pcmBytes": pcm_bytes,
        "sampleRate": sample_rate,
        "channels": channels,
        "bitsPerSample": bits_per_sample,
        "owner": "pythonBackendLease",
        "cleanupCommand": "audioCaptureArtifactRelease",
    }))
}

fn finalize_capture_artifact_handoff(
    result: &mut AudioSidecarCallResult,
    lease: Option<CaptureArtifactLease>,
    handoff_requested: bool,
) {
    let Some(lease) = lease else {
        return;
    };
    let artifact = validate_capture_artifact(result, &lease);
    if handoff_requested {
        if let Some(artifact) = artifact {
            capture_artifact_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .insert(lease.lease_id.clone(), lease);
            if let Some(object) = result.payload.as_object_mut() {
                object.insert("captureArtifact".to_string(), artifact.clone());
                if let Some(preparation) = object
                    .get_mut("audioPreparation")
                    .and_then(Value::as_object_mut)
                {
                    preparation.insert("artifactExposed".to_string(), json!(true));
                    preparation.insert("artifact".to_string(), artifact);
                }
            }
            return;
        }
    }

    let _ = cleanup_or_retain_capture_artifact_lease(lease);
    if let Some(object) = result.payload.as_object_mut() {
        object.remove("captureArtifact");
        if let Some(preparation) = object
            .get_mut("audioPreparation")
            .and_then(Value::as_object_mut)
        {
            preparation.insert("artifactExposed".to_string(), json!(false));
            preparation.insert("artifact".to_string(), Value::Null);
            if handoff_requested {
                preparation.insert("state".to_string(), json!("invalidated"));
                preparation.insert(
                    "reason".to_string(),
                    json!("audioPreparationArtifactValidationFailed"),
                );
            }
        }
    }
}

fn release_capture_artifact(payload: Value) -> AudioSidecarCallResult {
    let lease_id = payload
        .get("leaseId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if lease_id.len() != 32 || !lease_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return unavailable_result(
            "audioCaptureArtifactLeaseInvalid",
            "capture artifact release requires a valid lease identifier",
            json!({"released": false}),
            None,
            None,
        );
    }
    let lease = capture_artifact_leases()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .remove(&lease_id);
    let (released, reason) = match lease {
        Some(lease) if cleanup_capture_artifact_lease(lease.clone()) => {
            (true, "audioCaptureArtifactReleased")
        }
        Some(lease) => {
            capture_artifact_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .insert(lease_id.clone(), lease);
            (false, "audioCaptureArtifactCleanupFailed")
        }
        None => (false, "audioCaptureArtifactAlreadyReleased"),
    };
    if released || reason == "audioCaptureArtifactAlreadyReleased" {
        capture_stop_result_cache()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .retain(|_, cached| {
                cached
                    .result
                    .payload
                    .get("captureArtifact")
                    .and_then(|value| value.get("leaseId"))
                    .and_then(Value::as_str)
                    != Some(lease_id.as_str())
            });
    }
    AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "released": released,
            "reason": reason,
        }),
        executable_available: audio_sidecar_executable_available(),
        executable_path_hash: None,
        pid: None,
    }
}

fn status_audio_sidecar_capture(payload: Value) -> AudioSidecarCallResult {
    let stream_id = payload
        .get("streamId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if stream_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({"active": false, "streamId": "", "reason": "missingStreamId"}),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_sidecars();
    let Some(sidecar) = sessions.get_mut(&stream_id) else {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({"active": false, "streamId": stream_id, "reason": "noActiveCapture"}),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    };
    let path_hash = sidecar.path_hash.clone();
    let pid = Some(sidecar.pid);
    match sidecar.child.try_wait() {
        Ok(Some(status)) => {
            let _ = sessions.remove(&stream_id);
            return AudioSidecarCallResult {
                success: true,
                error_code: None,
                fallback_reason: None,
                payload: json!({
                    "active": false,
                    "streamId": stream_id,
                    "reason": "captureProcessExited",
                    "exitStatus": status.code(),
                }),
                executable_available: true,
                executable_path_hash: path_hash,
                pid,
            };
        }
        Err(err) => {
            return unavailable_result(
                "audioSidecarStatusFailed",
                format!("Rust audio capture status check failed: {err}"),
                json!({"active": false, "streamId": stream_id, "reason": "captureStatusFailed"}),
                path_hash,
                pid,
            );
        }
        Ok(None) => {}
    }

    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, "captureStatus", json!({"streamId": stream_id}));
    if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        let _ = sessions.remove(&stream_id);
        return unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({"active": false, "streamId": stream_id, "reason": "captureStatusWriteFailed"}),
            path_hash,
            pid,
        );
    }
    match read_sidecar_response_line_with_timeout(
        &sidecar.response_rx,
        SIDECAR_STATUS_RESPONSE_TIMEOUT,
    ) {
        Ok(line) => parse_sidecar_response(&line, &request_id, path_hash, pid),
        Err(result) => {
            let _ = sidecar.child.kill();
            let _ = sidecar.child.wait();
            let _ = sessions.remove(&stream_id);
            with_process_identity(result, path_hash, pid)
        }
    }
}

fn stop_audio_sidecar_prewarm(payload: Value) -> AudioSidecarCallResult {
    let prewarm_id = payload
        .get("prewarmId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if prewarm_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "prewarmId": "",
                "reason": "missingPrewarmId",
            }),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_prewarm_sidecars();
    let Some(sidecar) = sessions.get_mut(&prewarm_id) else {
        if let Some(result) = cached_prewarm_stop_result(&prewarm_id) {
            return result;
        }
        let executable_available = audio_sidecar_executable_available();
        let reason = if executable_available {
            "noActivePrewarm"
        } else {
            "noRustAudioSidecar"
        };
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "prewarmId": prewarm_id,
                "reason": reason,
            }),
            executable_available,
            executable_path_hash: None,
            pid: None,
        };
    };
    sidecar.prewarm_stop_pending = true;
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(
        &request_id,
        "prewarmStop",
        json!({
            "prewarmId": prewarm_id,
        }),
    );
    let path_hash = sidecar.path_hash.clone();
    let pid = Some(sidecar.pid);
    let mut result = if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
                "prewarmId": prewarm_id,
                "stopped": false,
            }),
            path_hash.clone(),
            pid,
        )
    } else {
        match read_sidecar_response_line(&sidecar.response_rx) {
            Ok(line) => parse_sidecar_response(&line, &request_id, path_hash.clone(), pid),
            Err(result) => with_process_identity(result, path_hash.clone(), pid),
        }
    };
    let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
    let exit = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    confirm_prewarm_stop_after_exit(&mut result, &prewarm_id, &exit);
    if let Some(object) = result.payload.as_object_mut() {
        object.insert(
            "sidecarUptimeMs".to_string(),
            json!(sidecar
                .started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u64::MAX)) as u64),
        );
        object.insert(
            "exitStatus".to_string(),
            json!(exit.status.as_ref().and_then(|value| value.code())),
        );
        insert_sidecar_exit_info_fields(object, &exit);
        object.insert("sidecarPid".to_string(), json!(sidecar.pid));
        object.insert("sidecarPathHash".to_string(), json!(path_hash));
    }
    if exit.status.is_some() {
        sessions.remove(&prewarm_id);
        cache_prewarm_stop_result(&prewarm_id, &result);
    }
    result
}

fn confirm_prewarm_stop_after_exit(
    result: &mut AudioSidecarCallResult,
    prewarm_id: &str,
    exit: &SidecarExitInfo,
) {
    let process_exited = exit.status.is_some();
    if !result.payload.is_object() {
        result.payload = json!({});
    }
    let object = result.payload.as_object_mut().unwrap();
    object.insert("prewarmId".to_string(), json!(prewarm_id));
    object.insert("processExited".to_string(), json!(process_exited));
    object.insert("stopped".to_string(), json!(process_exited));
    if process_exited {
        if let Some(error) = result.error_code.take() {
            object.insert("stopCommandError".to_string(), json!(error));
        }
        result.fallback_reason = None;
        result.success = true;
    } else {
        result.success = false;
        result.error_code = Some("audioPrewarmStopUnconfirmed".to_string());
        result.fallback_reason =
            Some("Microphone producer process exit was not confirmed".to_string());
    }
}

fn status_audio_sidecar_prewarm(payload: Value) -> AudioSidecarCallResult {
    let prewarm_id = payload_prewarm_id(&payload);
    if prewarm_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "active": false,
                "prewarmId": "",
                "reason": "missingPrewarmId",
            }),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_prewarm_sidecars();
    if !sessions.contains_key(&prewarm_id) {
        let executable_available = audio_sidecar_executable_available();
        let reason = if executable_available {
            "noActivePrewarm"
        } else {
            "noRustAudioSidecar"
        };
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "active": false,
                "prewarmId": prewarm_id,
                "reason": reason,
            }),
            executable_available,
            executable_path_hash: None,
            pid: None,
        };
    }
    if sessions[&prewarm_id].prewarm_stop_pending {
        return unavailable_result(
            "audioPrewarmStopPending",
            "The previous microphone producer is still stopping",
            json!({"active": false, "prewarmId": prewarm_id, "reason": "prewarmStopPending"}),
            sessions[&prewarm_id].path_hash.clone(),
            Some(sessions[&prewarm_id].pid),
        );
    }

    let exited = {
        let sidecar = sessions.get_mut(&prewarm_id).unwrap();
        match sidecar.child.try_wait() {
            Ok(Some(status)) => Some((status, sidecar.path_hash.clone(), sidecar.pid)),
            Ok(None) => None,
            Err(err) => {
                let path_hash = sidecar.path_hash.clone();
                let pid = sidecar.pid;
                sidecar.prewarm_stop_pending = true;
                let mut result = unavailable_result(
                    "audioPrewarmStopPending",
                    format!("Rust audio prewarm status check failed: {err}"),
                    json!({
                        "sidecar": AUDIO_SIDECAR_NAME,
                        "active": false,
                        "prewarmId": prewarm_id,
                        "reason": "prewarmStopPending",
                    }),
                    path_hash,
                    Some(pid),
                );
                if let Some(object) = result.payload.as_object_mut() {
                    object.insert("sidecarPid".to_string(), json!(pid));
                }
                return result;
            }
        }
    };
    if let Some((status, path_hash, pid)) = exited {
        let _ = sessions.remove(&prewarm_id);
        let mut result = AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "active": false,
                "prewarmId": prewarm_id,
                "reason": "prewarmProcessExited",
                "exitStatus": status.code(),
                "sidecarPid": pid,
                "sidecarPathHash": path_hash,
            }),
            executable_available: true,
            executable_path_hash: path_hash,
            pid: Some(pid),
        };
        let exit = SidecarExitInfo {
            status: Some(status),
            killed_after_timeout: false,
            wait_error: None,
        };
        confirm_prewarm_stop_after_exit(&mut result, &prewarm_id, &exit);
        cache_prewarm_stop_result(&prewarm_id, &result);
        return result;
    }

    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(
        &request_id,
        "prewarmStatus",
        json!({
            "prewarmId": prewarm_id,
        }),
    );

    let mut exit_after_status_error = None;
    let mut response = {
        let sidecar = sessions.get_mut(&prewarm_id).unwrap();
        let path_hash = sidecar.path_hash.clone();
        let pid = Some(sidecar.pid);
        if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
            exit_after_status_error = Some(wait_for_sidecar_exit_or_kill(
                &mut sidecar.child,
                Duration::ZERO,
            ));
            unavailable_result(
                "audioSidecarWriteFailed",
                err,
                json!({
                    "sidecar": AUDIO_SIDECAR_NAME,
                    "active": false,
                    "prewarmId": prewarm_id,
                    "reason": "prewarmStatusWriteFailed",
                }),
                path_hash,
                pid,
            )
        } else {
            match read_sidecar_response_line_with_timeout(
                &sidecar.response_rx,
                SIDECAR_STATUS_RESPONSE_TIMEOUT,
            ) {
                Ok(line) => parse_sidecar_response(&line, &request_id, path_hash.clone(), pid),
                Err(result) => {
                    exit_after_status_error = Some(wait_for_sidecar_exit_or_kill(
                        &mut sidecar.child,
                        Duration::ZERO,
                    ));
                    with_process_identity(result, path_hash, pid)
                }
            }
        }
    };

    if let Some(exit) = exit_after_status_error {
        if exit.status.is_some() {
            let _ = sessions.remove(&prewarm_id);
            let mut stop_result = response.clone();
            confirm_prewarm_stop_after_exit(&mut stop_result, &prewarm_id, &exit);
            cache_prewarm_stop_result(&prewarm_id, &stop_result);
        } else if let Some(sidecar) = sessions.get_mut(&prewarm_id) {
            sidecar.prewarm_stop_pending = true;
            response.error_code = Some("audioPrewarmStopPending".to_string());
            response.fallback_reason =
                Some("Microphone producer process exit was not confirmed".to_string());
            response.payload = json!({
                "active": false,
                "prewarmId": prewarm_id,
                "reason": "prewarmStopPending",
            });
        }
    }

    if response.success
        && !response
            .payload
            .get("active")
            .and_then(Value::as_bool)
            .unwrap_or(false)
    {
        drop(sessions);
        let stop_result = stop_audio_sidecar_prewarm(json!({"prewarmId": prewarm_id}));
        if !stop_result.success {
            return unavailable_result(
                "audioPrewarmStopPending",
                "Microphone producer process exit was not confirmed",
                json!({"active": false, "prewarmId": prewarm_id, "reason": "prewarmStopPending"}),
                stop_result.executable_path_hash,
                stop_result.pid,
            );
        }
    }
    response
}

fn call_audio_sidecar_command_once(
    program: &Path,
    command: &str,
    payload: Value,
) -> AudioSidecarCallResult {
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, command, payload);
    let shutdown = shutdown_request();
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let mut sidecar = match spawn_audio_sidecar_process(program, path_hash.clone()) {
        Ok(sidecar) => sidecar,
        Err(result) => return result,
    };

    let write_result = (|| -> Result<(), String> {
        write_sidecar_json_line(&mut sidecar.stdin, &request)?;
        write_sidecar_json_line(&mut sidecar.stdin, &shutdown)?;
        Ok(())
    })();

    if let Err(err) = write_result {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        return unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash,
            Some(sidecar.pid),
        );
    }

    let response = match read_sidecar_response_line(&sidecar.response_rx) {
        Ok(line) => {
            parse_sidecar_response(&line, &request_id, path_hash.clone(), Some(sidecar.pid))
        }
        Err(result) => with_process_identity(result, path_hash.clone(), Some(sidecar.pid)),
    };
    let exit = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    if response.error_code.as_deref() == Some("audioSidecarEmptyResponse") {
        return with_exit_status(response, &exit);
    }
    response
}
