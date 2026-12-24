use super::*;
use std::{
    fs,
    sync::{atomic::AtomicBool, Arc},
    time::SystemTime,
};

fn unique_test_dir(label: &str) -> PathBuf {
    let mut dir = env::temp_dir();
    let unique = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    dir.push(format!("scriber-audio-sidecar-{label}-{unique}"));
    fs::create_dir_all(&dir).unwrap();
    dir
}

#[test]
fn status_request_writes_a_complete_packet_and_retries_partial_writes() {
    struct Pipe {
        bytes: Vec<u8>,
        limit: usize,
        writes: usize,
        flushed: bool,
    }

    impl Write for Pipe {
        fn write(&mut self, data: &[u8]) -> io::Result<usize> {
            let count = self.limit.min(data.len());
            self.writes += 1;
            self.bytes.extend_from_slice(&data[..count]);
            Ok(count)
        }

        fn flush(&mut self) -> io::Result<()> {
            self.flushed = true;
            Ok(())
        }
    }

    let request = sidecar_request("status-id", "status", json!({"captureId": "meeting\nä"}));
    let mut expected = serde_json::to_vec(&request).unwrap();
    expected.push(b'\n');
    for limit in [usize::MAX, 7] {
        let mut pipe = Pipe {
            bytes: Vec::new(),
            limit,
            writes: 0,
            flushed: false,
        };
        write_sidecar_json_line(&mut pipe, &request).unwrap();
        assert_eq!(pipe.bytes, expected);
        assert_eq!(pipe.writes, expected.len().div_ceil(limit));
        assert!(pipe.flushed);
    }
}

#[test]
fn sidecar_response_reader_rejects_oversized_lines() {
    let mut input = io::Cursor::new(vec![b'x'; SIDECAR_JSON_LINE_MAX_BYTES + 1]);
    let mut line = String::new();

    let error = read_json_line_limited(&mut input, &mut line).unwrap_err();

    assert_eq!(error.kind(), io::ErrorKind::InvalidData);
}

#[cfg(windows)]
fn long_running_test_process() -> Command {
    let mut command = Command::new("cmd");
    command.args(["/C", "ping -n 30 127.0.0.1 >NUL"]);
    command
}

#[cfg(not(windows))]
fn long_running_test_process() -> Command {
    let mut command = Command::new("sh");
    command.args(["-c", "sleep 30"]);
    command
}

#[cfg(windows)]
fn quick_exit_test_process(exit_code: i32) -> Command {
    let mut command = Command::new("cmd");
    command.args(["/C", &format!("exit /B {exit_code}")]);
    command
}

#[cfg(not(windows))]
fn quick_exit_test_process(exit_code: i32) -> Command {
    let mut command = Command::new("sh");
    command.args(["-c", &format!("exit {exit_code}")]);
    command
}

fn spawn_test_process(mut command: Command) -> Child {
    command
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    hide_child_console_window(&mut command);
    command.spawn().unwrap()
}

#[test]
fn audio_sidecar_executable_lookup_uses_allowlisted_names() {
    let dir = unique_test_dir("lookup");
    let executable = dir.join(audio_sidecar_executable_names()[0]);
    fs::write(&executable, b"test").unwrap();
    let rejected = dir.join("cmd.exe");
    fs::write(rejected, b"test").unwrap();

    let found = find_audio_sidecar_executable_in_dirs(
        std::slice::from_ref(&dir),
        audio_sidecar_executable_names(),
    );

    assert_eq!(found, Some(executable.clone()));
    fs::remove_file(executable).unwrap();
    assert_eq!(
        find_audio_sidecar_executable_in_dirs(
            std::slice::from_ref(&dir),
            audio_sidecar_executable_names(),
        ),
        None,
        "an unrelated executable must not become a sidecar fallback"
    );
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn audio_sidecar_executable_dirs_prefer_root_binary_over_legacy_resource_dir() {
    let exe_parent = PathBuf::from(r"C:\Program Files\Scriber");
    let dirs = audio_sidecar_executable_dirs_for(Some(&exe_parent), None);

    let root_index = dirs
        .iter()
        .position(|dir| dir == &exe_parent)
        .expect("root directory missing");
    let resource_index = dirs
        .iter()
        .position(|dir| dir == &exe_parent.join("audio-sidecar"))
        .expect("audio-sidecar resource directory missing");

    assert!(root_index < resource_index);
    assert!(dirs.contains(&exe_parent.join("resources").join("audio-sidecar")));
}

#[test]
fn audio_lifecycle_holds_owner_lanes_until_operation_finishes() {
    for (command, microphone, meeting) in [
        ("captureStart", true, false),
        ("captureStop", true, false),
        ("prewarmStart", true, false),
        ("prewarmStop", true, false),
        ("prewarmStatus", true, false),
        ("meetingCaptureStart", true, true),
        ("meetingCaptureStop", false, true),
    ] {
        // Concurrent shell shutdown can reject a queued start before its
        // operation runs. Retry only that defined cancellation outcome.
        let observed = (0..4)
            .map(|_| {
                with_audio_lifecycle_lane(command, || {
                    unavailable_result(
                        "testObservation",
                        "Owner lanes observed inside the protected operation",
                        json!({
                            "microphoneHeld": matches!(microphone_audio_lifecycle_lane().try_lock(),
                                Err(std::sync::TryLockError::WouldBlock)),
                            "meetingHeld": matches!(meeting_audio_lifecycle_lane().try_lock(),
                                Err(std::sync::TryLockError::WouldBlock)),
                        }),
                        None,
                        None,
                    )
                })
            })
            .find(|result| result.error_code.as_deref() != Some("audioLifecycleStartInvalidated"))
            .expect("operation did not run after shutdown retries");
        // Other tests may own unrelated lanes; only require the lanes
        // which this operation must hold for its whole lifetime.
        if microphone {
            assert_eq!(observed.payload["microphoneHeld"], true, "{command}");
        }
        if meeting {
            assert_eq!(observed.payload["meetingHeld"], true, "{command}");
        }
    }
}

#[test]
fn production_wav_lease_is_shell_owned_handed_off_and_released() {
    // The lease registry is process-global. Keep parallel shutdown tests
    // from draining it between handoff and the explicit release asserted
    // below.
    let _lifecycle_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let mut payload = json!({
        "sampleRate": 16000,
        "channels": 1,
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_file_v1",
            "sampleRate": 16000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 64,
            "maxPcmBytes": 67108864,
        },
        "artifactLease": {
            "schemaVersion": "1",
            "leaseId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "path": r"C:\caller-controlled.wav",
        },
    });
    let lease = prepare_capture_artifact_lease(&mut payload)
        .unwrap()
        .expect("production implementation should allocate a lease");
    assert_ne!(lease.lease_id, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
    assert_eq!(
        payload["artifactLease"]["leaseId"].as_str(),
        Some(lease.lease_id.as_str())
    );
    assert!(capture_artifact_path_is_owned(&lease.path));

    let mut wav = vec![0_u8; 48];
    wav[0..4].copy_from_slice(b"RIFF");
    wav[4..8].copy_from_slice(&40_u32.to_le_bytes());
    wav[8..12].copy_from_slice(b"WAVE");
    wav[12..16].copy_from_slice(b"fmt ");
    wav[16..20].copy_from_slice(&16_u32.to_le_bytes());
    wav[20..22].copy_from_slice(&1_u16.to_le_bytes());
    wav[22..24].copy_from_slice(&1_u16.to_le_bytes());
    wav[24..28].copy_from_slice(&16_000_u32.to_le_bytes());
    wav[28..32].copy_from_slice(&32_000_u32.to_le_bytes());
    wav[32..34].copy_from_slice(&2_u16.to_le_bytes());
    wav[34..36].copy_from_slice(&16_u16.to_le_bytes());
    wav[36..40].copy_from_slice(b"data");
    wav[40..44].copy_from_slice(&4_u32.to_le_bytes());
    wav[44..48].copy_from_slice(&[1, 2, 3, 4]);
    fs::write(&lease.path, wav).unwrap();

    let mut result = AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "audioPreparation": {
                "state": "ready",
                "artifactExposed": true,
                "plan": {
                    "schemaVersion": "1",
                    "format": "wav_pcm16",
                    "implementation": "wav_pcm16_file_v1",
                    "sampleRate": 16000,
                    "channels": 1,
                    "bitsPerSample": 16,
                    "queueCapacityFrames": 64,
                    "maxPcmBytes": 67108864,
                },
                "artifact": {
                    "schemaVersion": "1",
                    "leaseId": lease.lease_id,
                    "path": lease.path,
                    "format": "wav_pcm16",
                    "contentType": "audio/wav",
                    "byteLength": 48,
                    "pcmBytes": 4,
                    "sampleRate": 16000,
                    "channels": 1,
                    "bitsPerSample": 16,
                    "owner": "tauriShellPendingHandoff",
                    "cleanupCommand": "audioCaptureArtifactRelease",
                },
            },
        }),
        executable_available: true,
        executable_path_hash: None,
        pid: None,
    };
    finalize_capture_artifact_handoff(&mut result, Some(lease.clone()), true);
    assert_eq!(
        result.payload["captureArtifact"]["owner"],
        "pythonBackendLease"
    );
    assert!(lease.path.exists());

    let released = release_capture_artifact(json!({"leaseId": lease.lease_id}));
    assert!(released.success);
    assert_eq!(released.payload["released"], true);
    assert!(!lease.path.exists());
}

#[test]
fn capture_artifact_validation_failure_deletes_untrusted_candidate() {
    // Match capture admission: concurrent shutdown must not remove the
    // shared artifact directory between lease preparation and the write.
    let _lifecycle_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let mut payload = json!({
        "sampleRate": 16000,
        "channels": 1,
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_file_v1",
            "sampleRate": 16000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 64,
            "maxPcmBytes": 67108864,
        },
    });
    let lease = prepare_capture_artifact_lease(&mut payload)
        .unwrap()
        .unwrap();
    fs::write(&lease.path, b"not-a-wave").unwrap();
    let mut result = AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "audioPreparation": {
                "state": "ready",
                "artifact": {
                    "leaseId": lease.lease_id,
                    "path": lease.path,
                    "format": "wav_pcm16",
                    "contentType": "audio/wav",
                    "byteLength": 10,
                    "pcmBytes": 0,
                    "sampleRate": 16000,
                    "channels": 1,
                    "bitsPerSample": 16,
                },
            },
        }),
        executable_available: true,
        executable_path_hash: None,
        pid: None,
    };

    finalize_capture_artifact_handoff(&mut result, Some(lease.clone()), true);

    assert_eq!(result.payload["audioPreparation"]["state"], "invalidated");
    assert!(result.payload.get("captureArtifact").is_none());
    assert!(!lease.path.exists());
}

#[test]
fn successful_prewarm_becomes_ready_before_active_capture_is_stopped() {
    let events = Arc::new(Mutex::new(Vec::new()));
    let start_events = Arc::clone(&events);
    let drain_events = Arc::clone(&events);

    let result = start_prewarm_then_reconcile_capture(
        move || {
            start_events.lock().unwrap().push("prewarm_ready");
            AudioSidecarCallResult {
                success: true,
                error_code: None,
                fallback_reason: None,
                payload: json!({"prewarmId": "ready-prewarm"}),
                executable_available: true,
                executable_path_hash: None,
                pid: Some(42),
            }
        },
        move |reason| {
            assert_eq!(reason, "prewarmReadyReplacedActiveCapture");
            drain_events.lock().unwrap().push("capture_stop");
            1
        },
    );

    assert!(result.success);
    assert_eq!(
        events.lock().unwrap().as_slice(),
        ["prewarm_ready", "capture_stop"]
    );
}

#[test]
fn failed_prewarm_does_not_stop_still_usable_active_capture() {
    let drain_called = Arc::new(AtomicBool::new(false));
    let drain_called_from_transition = Arc::clone(&drain_called);

    let result = start_prewarm_then_reconcile_capture(
        || AudioSidecarCallResult {
            success: false,
            error_code: Some("audioPrewarmUnavailable".to_string()),
            fallback_reason: Some("test".to_string()),
            payload: json!({}),
            executable_available: true,
            executable_path_hash: None,
            pid: None,
        },
        move |_| {
            drain_called_from_transition.store(true, Ordering::SeqCst);
            1
        },
    );

    assert!(!result.success);
    assert!(!drain_called.load(Ordering::SeqCst));
}

#[test]
fn lifecycle_epoch_invalidates_only_starts_accepted_before_shutdown() {
    assert!(lifecycle_start_epoch_is_current(Some(40), 40));
    assert!(!lifecycle_start_epoch_is_current(Some(40), 41));
    assert!(!lifecycle_start_epoch_is_current(Some(40), 42));
    assert!(lifecycle_start_epoch_is_current(Some(42), 42));
    assert!(!lifecycle_start_epoch_is_current(Some(43), 43));
    assert!(!lifecycle_start_epoch_is_current(Some(43), 44));
    assert!(lifecycle_start_epoch_is_current(Some(44), 44));
    assert!(lifecycle_start_epoch_is_current(None, 42));
}

#[test]
fn audio_sidecar_capture_stop_without_stream_id_is_idempotent() {
    let result = call_audio_sidecar_command("captureStop", json!({}));

    assert!(result.success);
    assert_eq!(result.payload["stopped"], false);
    assert_eq!(result.payload["reason"], "missingStreamId");
}

#[test]
fn capture_stop_result_cache_preserves_terminal_eos_and_timing_markers() {
    let stream_id = format!("cache-test-{}", Uuid::new_v4().simple());
    let result = AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "stopped": true,
            "streamId": stream_id,
            "eosWritten": true,
            "timingMarkers": {
                "last_audio_frame_captured": 10,
                "capture_stopped": 20,
                "encoder_tail_started": 30,
                "encoder_tail_completed": 40,
            },
        }),
        executable_available: true,
        executable_path_hash: Some("path-hash".to_string()),
        pid: Some(42),
    };

    cache_capture_stop_result(&stream_id, &result);
    let cached = cached_capture_stop_result(&stream_id).unwrap();

    assert!(cached.success);
    assert_eq!(cached.payload["eosWritten"], true);
    assert_eq!(
        cached.payload["timingMarkers"]["encoder_tail_completed"],
        40
    );
}

#[test]
fn audio_sidecar_prewarm_stop_without_prewarm_id_is_idempotent() {
    let result = call_audio_sidecar_command("prewarmStop", json!({}));

    assert!(result.success);
    assert_eq!(result.payload["stopped"], false);
    assert_eq!(result.payload["reason"], "missingPrewarmId");
}

// The subprocess exits only after its stdin receives a command. Its
// response channel is controlled by the parent, so no timing sleeps or
// audio hardware are needed to exercise lost/failed acknowledgements.
#[test]
#[ignore = "subprocess fixture; invoked explicitly by prewarm lifecycle tests"]
fn prewarm_stop_test_child() {
    if env::var("SCRIBER_TEST_PREWARM_STOP_CHILD").as_deref() == Ok("1") {
        let mut request = String::new();
        io::stdin().read_line(&mut request).unwrap();
    }
}

fn prewarm_stop_test_sidecar() -> ActiveAudioSidecar {
    let mut child = Command::new(env::current_exe().unwrap())
        .args([
            "--exact",
            "audio_sidecar_client::tests::prewarm_stop_test_child",
            "--ignored",
            "--nocapture",
        ])
        .env("SCRIBER_TEST_PREWARM_STOP_CHILD", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let stdin = child.stdin.take().unwrap();
    let (response_tx, response_rx) = mpsc::channel();
    response_tx.send(SidecarOutput::Eof).unwrap();
    ActiveAudioSidecar {
        pid: child.id(),
        child,
        stdin,
        response_rx,
        path_hash: Some("test-sidecar".to_string()),
        started_at: Instant::now(),
        capture_artifact_lease: None,
        prewarm_stop_pending: false,
    }
}

#[test]
fn prewarm_stop_retries_replay_confirmed_exit_after_lost_response() {
    let _lifecycle_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let id = format!("stop-retry-{}", Uuid::new_v4().simple());
    lock_active_audio_prewarm_sidecars().insert(id.clone(), prewarm_stop_test_sidecar());

    let stopped = stop_audio_sidecar_prewarm(json!({"prewarmId": id}));
    assert!(stopped.success, "{stopped:?}");
    assert_eq!(stopped.payload["stopped"], true);
    assert_eq!(stopped.payload["processExited"], true);
    assert_eq!(
        stopped.payload["stopCommandError"],
        "audioSidecarEmptyResponse"
    );
    assert!(!lock_active_audio_prewarm_sidecars().contains_key(&id));
    // A device refresh or active recording may delay retry beyond the
    // capture-stop cache TTL. Prewarm stop proof must survive that pause.
    prewarm_stop_result_cache()
        .lock()
        .unwrap()
        .get_mut(&id)
        .unwrap()
        .completed_at = Instant::now() - Duration::from_secs(3_600);
    let retry = stop_audio_sidecar_prewarm(json!({"prewarmId": id}));
    assert!(retry.success);
    assert_eq!(retry.payload, stopped.payload);
    prewarm_stop_result_cache().lock().unwrap().remove(&id);
}

#[test]
fn prewarm_status_cleanup_preserves_stop_proof_for_refresh_retry() {
    let _lifecycle_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let id = format!("status-stop-retry-{}", Uuid::new_v4().simple());
    lock_active_audio_prewarm_sidecars().insert(id.clone(), prewarm_stop_test_sidecar());

    let status = status_audio_sidecar_prewarm(json!({"prewarmId": id}));
    assert!(!status.success);
    assert!(!lock_active_audio_prewarm_sidecars().contains_key(&id));
    let retry = stop_audio_sidecar_prewarm(json!({"prewarmId": id}));
    assert!(retry.success);
    assert_eq!(retry.payload["stopped"], true);
    assert_eq!(retry.payload["processExited"], true);
    prewarm_stop_result_cache().lock().unwrap().remove(&id);
}

#[test]
fn prewarm_stop_without_exit_proof_cannot_be_cached_as_complete() {
    let id = format!("unconfirmed-stop-{}", Uuid::new_v4().simple());
    let mut result = AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({"stopped": true}),
        executable_available: true,
        executable_path_hash: None,
        pid: None,
    };
    let exit = SidecarExitInfo {
        status: None,
        killed_after_timeout: true,
        wait_error: Some("kill failed".to_string()),
    };

    confirm_prewarm_stop_after_exit(&mut result, &id, &exit);
    cache_prewarm_stop_result(&id, &result);

    assert!(!result.success);
    assert_eq!(result.payload["stopped"], false);
    assert_eq!(result.payload["processExited"], false);
    assert!(cached_prewarm_stop_result(&id).is_none());
}

#[test]
fn pending_prewarm_stop_blocks_all_new_microphone_producers() {
    let _microphone_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let id = format!("pending-stop-{}", Uuid::new_v4().simple());
    let mut sidecar = prewarm_stop_test_sidecar();
    sidecar.prewarm_stop_pending = true;
    lock_active_audio_prewarm_sidecars().insert(id.clone(), sidecar);

    let observed = ["captureStart", "prewarmStart", "meetingCaptureStart"].map(|command| {
        run_after_prewarm_stop_check(command, || {
            unavailable_result("unexpectedProducerStart", "test", json!({}), None, None)
        })
    });
    // Clean up the child before asserting, including on a broken start gate.
    let stopped = stop_audio_sidecar_prewarm(json!({"prewarmId": id}));
    prewarm_stop_result_cache().lock().unwrap().remove(&id);
    assert!(stopped.success);
    for result in observed {
        assert_eq!(
            result.error_code.as_deref(),
            Some("audioPrewarmStopPending")
        );
    }
}

#[test]
fn pending_prewarm_stop_is_not_inferred_from_an_unknown_id() {
    let id = format!("unknown-stop-{}", Uuid::new_v4().simple());
    let result = call_audio_sidecar_command("prewarmStop", json!({"prewarmId": id}));
    assert!(result.success);
    assert_eq!(result.payload["stopped"], false);
    assert_ne!(result.payload["processExited"], true);
}

#[test]
fn audio_sidecar_prewarm_status_without_prewarm_id_is_idempotent() {
    let result = call_audio_sidecar_command("prewarmStatus", json!({}));

    assert!(result.success);
    assert_eq!(result.payload["active"], false);
    assert_eq!(result.payload["reason"], "missingPrewarmId");
}

#[test]
fn audio_sidecar_shutdown_without_active_sessions_is_noop() {
    assert_eq!(shutdown_all_audio_sidecars("test"), 0);
}

#[cfg(windows)]
#[test]
fn audio_sidecar_process_name_reads_until_nul() {
    let mut raw = [0u16; 260];
    let text: Vec<u16> = "scriber-audio-sidecar.exe".encode_utf16().collect();
    raw[..text.len()].copy_from_slice(&text);
    raw[text.len()] = 0;
    raw[text.len() + 1] = 'x' as u16;

    assert_eq!(wide_process_name(&raw), "scriber-audio-sidecar.exe");
}

#[cfg(windows)]
#[test]
fn audio_sidecar_process_path_normalization_is_case_insensitive() {
    let upper = PathBuf::from(r"C:\Program Files\Scriber\scriber-audio-sidecar.exe");
    let lower = PathBuf::from(r"c:/program files/scriber/SCRIBER-AUDIO-SIDECAR.EXE");

    assert_eq!(
        normalized_process_path(&upper),
        normalized_process_path(&lower)
    );
}

#[test]
fn sidecar_wait_reports_clean_process_exit() {
    let mut child = spawn_test_process(quick_exit_test_process(7));

    let exit = wait_for_sidecar_exit_or_kill(&mut child, Duration::from_secs(5));

    assert!(!exit.killed_after_timeout);
    assert_eq!(exit.status.and_then(|status| status.code()), Some(7));
    assert_eq!(exit.wait_error, None);
}

#[test]
fn sidecar_wait_kills_process_after_timeout() {
    let mut child = spawn_test_process(long_running_test_process());

    let exit = wait_for_sidecar_exit_or_kill(&mut child, Duration::from_millis(20));

    assert!(exit.killed_after_timeout);
    assert_eq!(exit.wait_error, None);
    assert!(child.try_wait().unwrap().is_some());
}

#[test]
fn sidecar_response_validation_rejects_request_id_mismatch() {
    let response = json!({
        "protocolVersion": AUDIO_SIDECAR_PROTOCOL_VERSION,
        "requestId": "wrong",
        "success": true,
        "payload": {}
    })
    .to_string();

    let result = parse_sidecar_response(&response, "expected", Some("hash".to_string()), Some(1));

    assert!(!result.success);
    assert_eq!(
        result.error_code.as_deref(),
        Some("audioSidecarRequestMismatch")
    );
}

#[test]
fn sidecar_response_read_is_bounded_by_timeout() {
    let (_tx, rx) = mpsc::channel();

    let result = read_sidecar_response_line_with_timeout(&rx, Duration::from_millis(1))
        .expect_err("an unresponsive sidecar must time out");

    assert_eq!(
        result.error_code.as_deref(),
        Some("audioSidecarResponseTimeout")
    );
    assert_eq!(result.payload["responseTimeoutMs"], 1);
}

fn spawn_standby_test_sidecar(eof_on_first_read: bool) -> ActiveAudioSidecar {
    let mut command = Command::new(env::current_exe().unwrap());
    command
        .args([
            "--exact",
            "audio_sidecar_client::tests::prewarm_stop_test_child",
            "--ignored",
            "--nocapture",
        ])
        .env("SCRIBER_TEST_PREWARM_STOP_CHILD", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    hide_child_console_window(&mut command);
    let mut child = command.spawn().unwrap();
    let pid = child.id();
    let stdin = child.stdin.take().unwrap();
    let (response_tx, response_rx) = mpsc::channel();
    if eof_on_first_read {
        response_tx.send(SidecarOutput::Eof).unwrap();
    } else {
        std::mem::forget(response_tx);
    }
    ActiveAudioSidecar {
        pid,
        child,
        stdin,
        response_rx,
        path_hash: Some("standby-test".to_string()),
        started_at: Instant::now() - Duration::from_secs(60),
        capture_artifact_lease: None,
        prewarm_stop_pending: false,
    }
}

#[test]
fn standby_sidecar_reuses_live_worker_without_opening_audio_and_resets_uptime() {
    let slot = StandbyAudioSidecarSlot::new();
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let sidecar = spawn_standby_test_sidecar(false);
    let expected_pid = sidecar.pid;

    assert!(slot.store_if_current(&program, sidecar, 0, || 0));
    let mut claimed = slot
        .take(&program)
        .expect("standby sidecar matching program should be claimed");
    assert_eq!(claimed.pid, expected_pid);
    assert!(
        claimed.started_at.elapsed() < Duration::from_secs(5),
        "claimed standby uptime must reset to session start"
    );
    assert!(
        claimed.child.try_wait().unwrap().is_none(),
        "standby child must remain alive with no audio commands sent"
    );
    assert!(slot.take(&program).is_none());
    stop_standby_sidecar_process(&mut claimed, "testCleanup");
    assert!(claimed.child.try_wait().unwrap().is_some());
}

#[test]
fn standby_sidecar_is_stopped_by_shutdown_and_blocks_terminal_refill() {
    let slot = StandbyAudioSidecarSlot::new();
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let sidecar = spawn_standby_test_sidecar(false);

    assert!(slot.store_if_current(&program, sidecar, 0, || 0));
    assert_eq!(slot.drain_for_shutdown("shellQuit"), 1);
    assert!(slot.lock_entry().is_none());
    assert!(
        !slot.refill_allowed(2),
        "terminal shutdown must prevent standby replenishment"
    );
}

#[test]
fn standby_sidecar_suspend_and_resume_for_updates() {
    let slot = StandbyAudioSidecarSlot::new();
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let sidecar = spawn_standby_test_sidecar(false);
    let rejected = spawn_standby_test_sidecar(false);

    assert!(slot.store_if_current(&program, sidecar, 0, || 0));
    assert_eq!(slot.suspend("desktopUpdateBegin"), 1);
    assert_eq!(slot.suspend("desktopUpdateBegin"), 0);
    assert!(!slot.refill_allowed(0));

    assert!(
        !slot.store_if_current(&program, rejected, 0, || 0),
        "suspended update state must discard newly spawned standby workers"
    );
    assert!(slot.lock_entry().is_none());

    slot.resume();
    assert!(slot.refill_allowed(0));
}

#[test]
fn standby_sidecar_exited_before_claim_is_discarded() {
    let slot = StandbyAudioSidecarSlot::new();
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let mut sidecar = spawn_standby_test_sidecar(false);
    let _ = sidecar.child.kill();
    let _ = sidecar.child.wait();

    assert!(slot.store_if_current(&program, sidecar, 0, || 0));
    assert!(
        slot.take(&program).is_none(),
        "an exited standby worker must be discarded so caller spawns fresh"
    );
}

#[test]
fn standby_sidecar_with_different_executable_path_is_stopped_not_reused() {
    let slot = StandbyAudioSidecarSlot::new();
    let program_a = PathBuf::from(r"C:\test\a\scriber-audio-sidecar.exe");
    let program_b = PathBuf::from(r"C:\test\b\scriber-audio-sidecar.exe");
    let sidecar = spawn_standby_test_sidecar(false);

    assert!(slot.store_if_current(&program_a, sidecar, 0, || 0));
    assert!(slot.take(&program_b).is_none());
    assert!(slot.lock_entry().is_none());
}

#[test]
fn standby_sidecar_spawn_discarded_when_lifecycle_epoch_changes() {
    let slot = StandbyAudioSidecarSlot::new();
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let sidecar = spawn_standby_test_sidecar(false);

    assert!(
        !slot.store_if_current(&program, sidecar, 0, || 2),
        "a standby worker spawned before shutdown must be stopped and discarded"
    );
    assert!(slot.lock_entry().is_none());
}

#[test]
fn standby_suspension_waits_for_a_worker_that_is_just_starting() {
    let slot: &'static StandbyAudioSidecarSlot = Box::leak(Box::new(StandbyAudioSidecarSlot::new()));
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let spawning = slot.lock_spawning();
    let suspension = thread::spawn(move || slot.suspend("desktopUpdateBegin"));
    while !slot.suspended.load(Ordering::Acquire) {
        thread::yield_now();
    }

    let sidecar = spawn_standby_test_sidecar(false);
    assert!(
        !suspension.is_finished(),
        "the update must not continue while a worker is being launched"
    );
    assert!(!slot.store_if_current(&program, sidecar, 0, || 0));
    drop(spawning);
    assert_eq!(suspension.join().unwrap(), 0);
    assert!(slot.lock_entry().is_none());
}

#[test]
fn standby_epoch_is_read_while_the_slot_is_locked() {
    let slot = StandbyAudioSidecarSlot::new();
    let program = PathBuf::from(r"C:\test\scriber-audio-sidecar.exe");
    let sidecar = spawn_standby_test_sidecar(false);
    assert!(!slot.store_if_current(&program, sidecar, 0, || {
        assert!(slot.entry.try_lock().is_err());
        2
    }));
}

#[test]
fn standby_retry_policy_only_retries_pre_response_pipe_failures() {
    for code in ["audioSidecarWriteFailed", "audioSidecarEmptyResponse"] {
        let result = unavailable_result(code, "test", json!({}), None, None);
        assert!(standby_failure_allows_fresh_retry(&result), "{code}");
    }
    for code in [
        "audioSidecarResponseTimeout",
        "audioCaptureUnavailable",
        "audioSidecarInvalidJson",
    ] {
        let result = unavailable_result(code, "test", json!({}), None, None);
        assert!(!standby_failure_allows_fresh_retry(&result), "{code}");
    }
}

#[test]
fn real_audio_sidecar_standby_capture_matches_cold_capture_and_recovers_from_dead_standby() {
    let Some(program) = find_audio_sidecar_executable() else {
        return;
    };
    if env::var("SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE").as_deref() != Ok("1") {
        return;
    }
    let _microphone_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let slot = standby_audio_sidecar_slot();
    slot.resume();
    if let Some(mut existing) = slot.lock_entry().take() {
        stop_standby_sidecar_process(&mut existing.sidecar, "testReset");
    }
    let payload = json!({
        "sampleRate": 16000,
        "channels": 1,
        "blockSize": 320,
        "devicePreference": "default",
    });

    // 1. Cold capture baseline
    let cold_start = start_audio_sidecar_capture_at(&program, payload.clone());
    assert!(cold_start.success, "{cold_start:?}");
    let cold_stream = cold_start.payload["streamId"].as_str().unwrap().to_string();
    let cold_stop = stop_audio_sidecar_capture(json!({"streamId": cold_stream}));
    assert!(cold_stop.success, "{cold_stop:?}");

    // 2. Warm standby capture (must reuse the exact standby PID)
    if let Some(mut existing) = slot.lock_entry().take() {
        stop_standby_sidecar_process(&mut existing.sidecar, "testReset");
    }
    assert!(warm_standby_audio_sidecar_for(&program));
    let standby_pid = slot
        .lock_entry()
        .as_ref()
        .map(|entry| entry.sidecar.pid)
        .expect("standby should be populated");

    let warm_start = start_audio_sidecar_capture_at(&program, payload.clone());
    assert!(warm_start.success, "{warm_start:?}");
    assert_eq!(warm_start.pid, Some(standby_pid));
    assert_eq!(
        warm_start.payload["captureSource"],
        cold_start.payload["captureSource"]
    );
    assert_eq!(
        warm_start.payload["sampleRate"],
        cold_start.payload["sampleRate"]
    );
    assert_eq!(
        warm_start.payload["channels"],
        cold_start.payload["channels"]
    );
    let warm_stream = warm_start.payload["streamId"].as_str().unwrap().to_string();
    let warm_stop = stop_audio_sidecar_capture(json!({"streamId": warm_stream}));
    assert!(warm_stop.success, "{warm_stop:?}");

    // 3. Dead standby with EOF on first command transparently retries fresh and succeeds
    if let Some(mut existing) = slot.lock_entry().take() {
        stop_standby_sidecar_process(&mut existing.sidecar, "testReset");
    }
    let dead_standby = spawn_standby_test_sidecar(true);
    let dead_pid = dead_standby.pid;
    let epoch = AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire);
    assert!(slot.store_if_current(&program, dead_standby, epoch, || epoch));
    let recovered = start_audio_sidecar_capture_at(&program, payload);
    assert!(recovered.success, "{recovered:?}");
    assert_ne!(recovered.pid, Some(dead_pid));
    let recovered_stream = recovered.payload["streamId"].as_str().unwrap().to_string();
    let recovered_stop = stop_audio_sidecar_capture(json!({"streamId": recovered_stream}));
    assert!(recovered_stop.success, "{recovered_stop:?}");

    if let Some(mut existing) = slot.lock_entry().take() {
        stop_standby_sidecar_process(&mut existing.sidecar, "testCleanup");
    }
}
