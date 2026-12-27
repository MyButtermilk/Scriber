use super::{
    handle_shell_ipc_request, response_line, shell_ipc_pipe_security_sddl, ShellIpcConfig,
    API_VERSION,
};
use serde_json::json;
use std::time::Instant;

#[cfg(windows)]
fn open_test_pipe(pipe_name: &str, timeout: std::time::Duration) -> std::fs::File {
    use std::{fs::OpenOptions, thread, time::Duration};

    let deadline = Instant::now() + timeout;
    loop {
        match OpenOptions::new().read(true).write(true).open(pipe_name) {
            Ok(file) => return file,
            Err(_) if Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(5));
            }
            Err(err) => panic!("could not connect to test shell IPC pipe: {err}"),
        }
    }
}

#[test]
fn shell_ipc_config_uses_private_pipe_and_token() {
    let config = ShellIpcConfig::new();

    assert!(config.pipe_name.starts_with(r"\\.\pipe\scriber-shell-"));
    assert!(config.token.len() >= 32);
    assert!(!config.pipe_name.contains(&config.token));
    assert_ne!(config.pipe_name_hash(), config.pipe_name);
    assert_eq!(config.pipe_name_hash().len(), 16);
}

#[test]
fn inject_text_mutation_lane_serializes_clipboard_side_effects() {
    use std::{sync::mpsc, thread, time::Duration};

    let first = super::inject_text_mutation_lock();
    let (acquired_tx, acquired_rx) = mpsc::sync_channel(1);
    let waiter = thread::spawn(move || {
        let _second = super::inject_text_mutation_lock();
        let _ = acquired_tx.send(());
    });

    assert!(acquired_rx.recv_timeout(Duration::from_millis(25)).is_err());
    drop(first);
    acquired_rx
        .recv_timeout(Duration::from_millis(250))
        .expect("second injection should proceed after the mutation lane is released");
    waiter.join().unwrap();
}

#[test]
fn successful_lifecycle_start_response_retains_cleanup_ownership() {
    use super::LifecycleStartResource;

    let capture_request = json!({"command": "audioCaptureStart"}).to_string();
    let capture_response =
        json!({"success": true, "payload": {"streamId": "stream-1"}}).to_string();
    assert_eq!(
        super::lifecycle_start_resource(&capture_request, &capture_response),
        Some(LifecycleStartResource::Capture("stream-1".to_string()))
    );

    let prewarm_request = json!({"command": "audioPrewarmStart"}).to_string();
    let prewarm_response =
        json!({"success": true, "payload": {"prewarmId": "prewarm-1"}}).to_string();
    assert_eq!(
        super::lifecycle_start_resource(&prewarm_request, &prewarm_response),
        Some(LifecycleStartResource::Prewarm("prewarm-1".to_string()))
    );

    let meeting_request = json!({"command": "audioMeetingResume"}).to_string();
    let meeting_response =
        json!({"success": true, "payload": {"captureId": "meeting-1"}}).to_string();
    assert_eq!(
        super::lifecycle_start_resource(&meeting_request, &meeting_response),
        Some(LifecycleStartResource::Meeting("meeting-1".to_string()))
    );

    let demoted_stop_request = json!({"command": "audioCaptureStop"}).to_string();
    let demoted_stop_response = json!({
        "success": true,
        "payload": {"demotedToPrewarm": true, "prewarmId": "prewarm-demoted"}
    })
    .to_string();
    assert_eq!(
        super::lifecycle_start_resource(&demoted_stop_request, &demoted_stop_response),
        Some(LifecycleStartResource::Prewarm(
            "prewarm-demoted".to_string()
        ))
    );

    let failed_response =
        json!({"success": false, "payload": {"streamId": "stream-2"}}).to_string();
    assert_eq!(
        super::lifecycle_start_resource(&capture_request, &failed_response),
        None
    );

    let delivery_request = json!({
        "apiVersion": API_VERSION,
        "requestId": "delivery-1",
        "command": "audioCaptureStart"
    })
    .to_string();
    let delivery_response = json!({
        "apiVersion": API_VERSION,
        "requestId": "delivery-1",
        "success": true,
        "payload": {"streamId": "stream-1"}
    })
    .to_string();
    let delivery = super::response_delivery(&delivery_request, &delivery_response)
        .expect("complete responses retain request-bound delivery ownership");
    assert_eq!(delivery.request_id, "delivery-1");
    assert_eq!(delivery.api_version, API_VERSION);
    assert_eq!(
        delivery.lifecycle_start,
        Some(LifecycleStartResource::Capture("stream-1".to_string()))
    );
    assert!(super::response_ack_matches(
        &json!({
            "apiVersion": API_VERSION,
            "requestId": "delivery-1",
            "type": "responseAck"
        })
        .to_string(),
        &delivery
    ));
    assert!(!super::response_ack_matches(
        &json!({
            "apiVersion": API_VERSION,
            "requestId": "another-request",
            "type": "responseAck"
        })
        .to_string(),
        &delivery
    ));
    assert!(super::response_delivery(
        &delivery_request,
        &delivery_response.replace("delivery-1", "mismatched-response")
    )
    .is_none());

    let failure_delivery = super::response_delivery(
        &delivery_request,
        &delivery_response.replace("\"success\":true", "\"success\":false"),
    )
    .expect("failed responses are acknowledged too");
    assert_eq!(failure_delivery.lifecycle_start, None);
}

#[test]
fn shell_command_panics_become_sanitized_responses() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "panic-request",
        "command": "ping"
    })
    .to_string();
    let response =
        super::contain_shell_ipc_request_panic(&request, || panic!("secret panic detail"));
    let response: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
    assert_eq!(response["requestId"], "panic-request");
    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "internalCommandPanic");
    assert_eq!(
        response["fallbackReason"],
        "shell command failed internally (ping)"
    );
    assert!(!response.to_string().contains("secret panic detail"));
}

#[cfg(windows)]
#[test]
fn connected_pipe_guard_closes_its_handle_during_unwind() {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::WAIT_FAILED,
        System::Threading::{CreateEventW, WaitForSingleObject},
    };

    let handle = unsafe { CreateEventW(ptr::null(), 1, 0, ptr::null()) };
    assert!(!handle.is_null());
    let unwind = std::panic::catch_unwind(|| {
        let _guard = super::ConnectedPipeGuard::new(handle);
        panic!("test unwind");
    });
    assert!(unwind.is_err());
    assert_eq!(unsafe { WaitForSingleObject(handle, 0) }, WAIT_FAILED);
}

#[cfg(windows)]
#[test]
fn stalled_shell_ipc_client_does_not_block_a_second_request() {
    use std::{
        io::{BufRead, BufReader, Write},
        sync::mpsc,
        thread,
        time::Duration,
    };

    let config = ShellIpcConfig::new();
    let server = super::start_shell_ipc_server(config.clone(), |_| {})
        .expect("server should start")
        .expect("Windows server should be available");

    let mut stalled_client = open_test_pipe(&config.pipe_name, Duration::from_secs(1));
    stalled_client
        .write_all(br#"{"apiVersion":"1""#)
        .expect("partial request should be written");
    thread::sleep(Duration::from_millis(20));

    // This connection must become available while the first client's 750 ms read timeout is
    // still running; a single-instance server cannot satisfy it within this deadline.
    let second_client = open_test_pipe(&config.pipe_name, Duration::from_millis(500));
    let token = config.token.clone();
    let (response_tx, response_rx) = mpsc::sync_channel(1);
    thread::spawn(move || {
        let result = (|| -> Result<String, String> {
            let mut client = second_client;
            let request = json!({
                "apiVersion": API_VERSION,
                "requestId": "parallel-ping",
                "command": "ping",
                "token": token,
                "payload": {}
            });
            client
                .write_all(format!("{request}\n").as_bytes())
                .map_err(|err| err.to_string())?;
            let mut response = String::new();
            BufReader::new(client)
                .read_line(&mut response)
                .map_err(|err| err.to_string())?;
            Ok(response)
        })();
        let _ = response_tx.send(result);
    });

    let response = response_rx
        .recv_timeout(Duration::from_secs(2))
        .expect("second request should finish")
        .expect("second request should succeed");
    let response: serde_json::Value =
        serde_json::from_str(response.trim()).expect("response should be valid JSON");
    assert_eq!(response["requestId"], "parallel-ping");
    assert_eq!(response["success"], true);
    assert_eq!(response["payload"]["pong"], true);

    drop(stalled_client);
    drop(server);
}

#[cfg(windows)]
#[test]
fn non_lifecycle_response_waits_for_request_bound_ack_not_client_close() {
    use std::{
        io::{BufRead, BufReader, Write},
        time::Duration,
    };

    let config = ShellIpcConfig::new();
    let server = super::start_shell_ipc_server(config.clone(), |_| {})
        .expect("server should start")
        .expect("Windows server should be available");
    let mut client = open_test_pipe(&config.pipe_name, Duration::from_secs(1));
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "slow-reader-ping",
        "command": "ping",
        "token": config.token,
        "payload": {}
    });
    client
        .write_all(format!("{request}\n").as_bytes())
        .expect("ping should be written");

    let mut response = String::new();
    BufReader::new(&mut client)
        .read_line(&mut response)
        .expect("client should receive the response");
    let response: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
    assert_eq!(response["requestId"], "slow-reader-ping");
    assert_eq!(response["success"], true);

    let acknowledgement = json!({
        "apiVersion": API_VERSION,
        "requestId": "slow-reader-ping",
        "type": "responseAck"
    });
    client
        .write_all(format!("{acknowledgement}\n").as_bytes())
        .expect("response acknowledgement should be written");

    // Keeping this client handle open after ACK must not keep the server worker alive.
    let next_client = open_test_pipe(&config.pipe_name, Duration::from_millis(250));
    drop(next_client);
    drop(client);
    drop(server);
}

#[cfg(windows)]
#[test]
fn a_client_that_reads_late_still_receives_a_non_lifecycle_response() {
    use std::{
        io::{BufRead, BufReader, Write},
        thread,
        time::Duration,
    };

    let config = ShellIpcConfig::new();
    let server = super::start_shell_ipc_server(config.clone(), |_| {})
        .expect("server should start")
        .expect("Windows server should be available");
    let mut client = open_test_pipe(&config.pipe_name, Duration::from_secs(1));
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "late-reader",
        "command": "ping",
        "token": config.token,
        "payload": {}
    });
    client
        .write_all(format!("{request}\n").as_bytes())
        .expect("ping should be written");

    // The response is already buffered. Disconnecting the pipe now would discard it.
    thread::sleep(Duration::from_millis(150));
    let mut response = String::new();
    BufReader::new(&mut client)
        .read_line(&mut response)
        .expect("a late reader should still receive the response");
    let response: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
    assert_eq!(response["requestId"], "late-reader");
    drop(client);
    drop(server);
}

#[cfg(windows)]
#[test]
fn shell_ipc_stays_reachable_while_several_clients_send_short_requests() {
    use std::{
        io::{BufRead, BufReader, Write},
        thread,
        time::Duration,
    };

    let config = ShellIpcConfig::new();
    let server = super::start_shell_ipc_server(config.clone(), |_| {})
        .expect("server should start")
        .expect("Windows server should be available");
    drop(open_test_pipe(&config.pipe_name, Duration::from_secs(1)));
    // A busy pipe is normal. A missing one means that no instance existed for a moment,
    // and the backend would report the command as failed.
    fn open_running_server(pipe_name: &str) -> std::fs::File {
        const ERROR_PIPE_BUSY: i32 = 231;
        loop {
            match std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .open(pipe_name)
            {
                Err(err) if err.raw_os_error() == Some(ERROR_PIPE_BUSY) => thread::yield_now(),
                result => return result.expect("a running server must always have a pipe"),
            }
        }
    }
    let clients: Vec<_> = (0..4)
        .map(|client_index| {
            let config = config.clone();
            thread::spawn(move || {
                for call in 0..250 {
                    let id = format!("client-{client_index}-{call}");
                    let mut client = open_running_server(&config.pipe_name);
                    let request = json!({
                        "apiVersion": API_VERSION, "requestId": id, "command": "ping",
                        "token": config.token, "payload": {}
                    });
                    client.write_all(format!("{request}\n").as_bytes()).unwrap();
                    let mut response = String::new();
                    BufReader::new(&mut client).read_line(&mut response).unwrap();
                    let response: serde_json::Value =
                        serde_json::from_str(response.trim()).unwrap();
                    assert_eq!(response["requestId"], id.as_str());
                    let ack = json!({
                        "apiVersion": API_VERSION, "requestId": id, "type": "responseAck"
                    });
                    client.write_all(format!("{ack}\n").as_bytes()).unwrap();
                }
            })
        })
        .collect();
    for client in clients {
        client.join().expect("every request should be answered");
    }

    let started = Instant::now();
    drop(server);
    assert!(started.elapsed() < Duration::from_millis(500));
}

#[cfg(windows)]
#[test]
fn cached_shell_ipc_security_attributes_reuses_single_descriptor() {
    let first = super::cached_shell_ipc_security_attributes().expect("SDDL should initialize");
    let second = super::cached_shell_ipc_security_attributes().expect("SDDL should stay cached");
    assert_eq!(first.as_ptr(), second.as_ptr());
}

#[cfg(windows)]
#[test]
fn shell_ipc_server_shutdown_does_not_flush_a_stalled_client() {
    use std::{
        io::Write,
        sync::mpsc,
        thread,
        time::{Duration, Instant},
    };

    let config = ShellIpcConfig::new();
    let (log_tx, log_rx) = mpsc::channel();
    let server = super::start_shell_ipc_server(config.clone(), move |message| {
        let _ = log_tx.send(message);
    })
    .expect("server should start")
    .expect("Windows server should be available");
    let mut stalled_client = open_test_pipe(&config.pipe_name, Duration::from_secs(1));
    stalled_client
        .write_all(br#"{"apiVersion":"1""#)
        .expect("partial request should be written");
    thread::sleep(Duration::from_millis(20));

    let started = Instant::now();
    drop(server);
    assert!(started.elapsed() < Duration::from_millis(500));
    assert!(log_rx
        .try_iter()
        .any(|message| message == "shell IPC server stopped"));

    drop(stalled_client);
}

#[test]
fn shell_ipc_pipe_security_sddl_is_restricted() {
    let sddl = shell_ipc_pipe_security_sddl(None);

    assert!(sddl.starts_with("D:P"));
    assert!(sddl.contains("(A;;GA;;;SY)"));
    assert!(sddl.contains("(A;;GA;;;BA)"));
    assert!(sddl.contains("(A;;GA;;;OW)"));
    assert!(!sddl.contains("WD"));
    assert!(!sddl.contains("AU"));
    assert!(!sddl.contains("IU"));
}

#[test]
fn shell_ipc_pipe_security_sddl_can_use_logon_sid() {
    let sddl = shell_ipc_pipe_security_sddl(Some("S-1-5-5-123-456"));

    assert!(sddl.contains("(A;;GA;;;SY)"));
    assert!(sddl.contains("(A;;GA;;;BA)"));
    assert!(sddl.contains("(A;;GA;;;S-1-5-5-123-456)"));
    assert!(!sddl.contains("(A;;GA;;;OW)"));
}

#[test]
fn clipboard_format_filter_keeps_registered_hglobal_and_rejects_handle_formats() {
    assert!(super::is_restorable_clipboard_format(8)); // CF_DIB
    assert!(super::is_restorable_clipboard_format(13)); // CF_UNICODETEXT
    assert!(super::is_restorable_clipboard_format(0xC000));
    assert!(super::is_restorable_clipboard_format(0xFFFF));
    assert!(!super::is_restorable_clipboard_format(0xBFFF));
    assert!(!super::is_restorable_clipboard_format(2)); // CF_BITMAP
    assert!(!super::is_restorable_clipboard_format(14)); // CF_ENHMETAFILE
}

#[test]
fn clipboard_restore_requires_a_nonzero_unchanged_sequence() {
    assert!(super::clipboard_sequence_is_unchanged(42, 42));
    assert!(!super::clipboard_sequence_is_unchanged(42, 43));
    assert!(!super::clipboard_sequence_is_unchanged(0, 0));
    assert!(!super::clipboard_sequence_is_unchanged(42, 0));
}

#[test]
fn shell_ipc_ping_requires_valid_token() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r1",
        "command": "ping",
        "token": "secret",
        "payload": {}
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["requestId"], "r1");
    assert_eq!(value["success"], true);
    assert_eq!(value["payload"]["pong"], true);
}

#[test]
fn diagnostic_logging_command_rejects_non_boolean_input() {
    for enabled in [json!("false"), json!(0), serde_json::Value::Null] {
        let request = json!({
            "apiVersion": API_VERSION, "requestId": "logging-validation",
            "command": "setDiagnosticLoggingEnabled", "token": "secret",
            "payload": {"enabled": enabled},
        })
        .to_string();
        let response = handle_shell_ipc_request(&request, "secret");
        let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
        assert_eq!(value["success"], false);
        assert_eq!(value["errorCode"], "invalidDiagnosticLoggingSetting");
    }
}

#[test]
fn shell_ipc_rejects_bad_token() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r2",
        "command": "ping",
        "token": "wrong",
        "payload": {}
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["requestId"], "r2");
    assert_eq!(value["success"], false);
    assert_eq!(value["errorCode"], "unauthorized");
}

#[test]
fn shell_ipc_capabilities_are_explicitly_limited() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r3",
        "command": "capabilities",
        "token": "secret",
        "payload": {}
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["success"], true);
    assert_eq!(value["payload"]["textInjection"], true);
    assert_eq!(value["payload"]["nativeDeviceEventsStatus"], true);
    assert_eq!(value["payload"]["audioEndpointInventory"], true);
    assert_eq!(value["payload"]["audioProbe"], true);
    assert_eq!(value["payload"]["audioCapturePrototype"], false);
    assert_eq!(value["payload"]["audioPrewarmPrototype"], false);
    assert_eq!(
        value["payload"]["audioFrameProtocol"]["version"],
        super::AUDIO_FRAME_VERSION
    );
    assert_eq!(value["payload"]["commands"][0], "ping");
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "injectText"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "nativeDeviceEventsStatus"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "audioEndpointInventory"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "audioProbe"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "audioCaptureStart"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "audioPrewarmStart"));
    assert_eq!(
        value["payload"]["nativeOverlay"]["windowLabel"],
        crate::native_overlay::OVERLAY_WINDOW_LABEL
    );
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "overlayPrepare"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "overlayShow"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "overlayHide"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "postProcessingFallbackNotify"));
    assert!(value["payload"]["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|command| command == "dictationInsertionSkippedNotify"));
}

#[test]
fn shell_ipc_fallback_notification_has_a_bounded_failure_contract() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r-fallback-notification",
        "command": "postProcessingFallbackNotify",
        "token": "secret",
        "payload": {
            "eventId": "post-processing-fallback:session-1",
            "primaryModel": "cerebras/gemma-4-31b",
            "fallbackModel": "minimax/minimax-m3:nitro"
        }
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["success"], false);
    assert_eq!(value["errorCode"], "desktopNotificationUnavailable");
    assert_eq!(value["payload"]["accepted"], false);
}

#[test]
fn shell_ipc_dictation_insertion_notice_never_returns_input_or_native_error_text() {
    for payload in [
        json!({ "reason": "target_unavailable" }),
        json!({ "reason": "PRIVATE_TEXT" }),
        json!({ "reason": "target_changed", "title": "PRIVATE_TEXT" }),
    ] {
        let request = json!({
            "apiVersion": API_VERSION,
            "requestId": "r-insertion-notice",
            "command": "dictationInsertionSkippedNotify",
            "token": "secret",
            "payload": payload,
        })
        .to_string();

        let response = handle_shell_ipc_request(&request, "secret");
        let value: serde_json::Value = serde_json::from_str(&response).unwrap();
        // The test shell never calls WinRT, even for a valid payload.
        assert_eq!(value["success"], false);
        assert_eq!(value["errorCode"], "desktopNotificationUnavailable");
        assert!(value["fallbackReason"].is_null());
        assert_eq!(value["payload"], json!({ "accepted": false }));
        assert!(!response.contains("PRIVATE_TEXT"));
    }
}

#[test]
fn shell_ipc_native_device_event_status_is_available() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r-native-events",
        "command": "nativeDeviceEventsStatus",
        "token": "secret",
        "payload": {}
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["requestId"], "r-native-events");
    assert_eq!(value["success"], true);
    assert_eq!(value["payload"]["source"], "tauri");
    assert_eq!(value["payload"]["monitorKind"], "wasapi-imm-notification");
    assert!(value["payload"].get("eventCount").is_some());
}

#[test]
fn shell_ipc_inject_text_rejects_missing_text_before_os_access() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r-inject",
        "command": "injectText",
        "token": "secret",
        "payload": {
            "restoreClipboard": true,
        }
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["requestId"], "r-inject");
    assert_eq!(value["success"], false);
    assert_eq!(value["errorCode"], "invalidPayload");
}

#[test]
fn parse_inject_text_options_clamps_retry_and_delay_values() {
    let payload = json!({
        "text": "hello",
        "expectedForegroundTitle": "Scriber Hot Path Text Target",
        "restoreClipboard": false,
        "restoreDelayMs": 999_999,
        "preDelayMs": 999_999,
        "preDelayMode": "auto",
        "dispatch": "ctrlV",
        "maxClipboardRetries": 999,
        "clipboardRetryDelayMs": 999_999,
        "deadlineMs": 999_999,
    });

    let options = super::parse_inject_text_options(&payload).unwrap();

    assert_eq!(options.text, "hello");
    assert_eq!(
        options.expected_foreground_title,
        "Scriber Hot Path Text Target"
    );
    assert!(!options.restore_clipboard);
    assert_eq!(options.restore_delay_ms, 30_000);
    assert_eq!(options.pre_delay_ms, 5_000);
    assert_eq!(options.pre_delay_mode, "auto");
    assert_eq!(options.max_clipboard_retries, 50);
    assert_eq!(options.clipboard_retry_delay_ms, 500);
    assert_eq!(options.deadline_ms, 30_000);
}

#[test]
fn parse_inject_text_options_rejects_unknown_pre_delay_mode() {
    let payload = json!({
        "text": "hello",
        "dispatch": "ctrlV",
        "preDelayMode": "guess",
    });

    let err = super::parse_inject_text_options(&payload).unwrap_err();

    assert_eq!(err.code, "invalidPreDelayMode");
}

#[test]
fn auto_pre_delay_policy_uses_rust_foreground_title_only_for_slow_apps() {
    let mut options = super::parse_inject_text_options(&json!({
        "text": "hello",
        "dispatch": "ctrlV",
        "preDelayMode": "auto",
        "preDelayMs": 80,
    }))
    .unwrap();

    assert_eq!(
        super::resolve_pre_delay_ms(&options, Some("Quarterly Report - Word")),
        80
    );
    assert_eq!(
        super::resolve_pre_delay_ms(&options, Some("Inbox - Outlook")),
        80
    );
    assert_eq!(
        super::resolve_pre_delay_ms(&options, Some("Scriber - Notepad")),
        0
    );
    assert_eq!(super::resolve_pre_delay_ms(&options, None), 0);

    options.pre_delay_mode = "fixed".to_string();
    assert_eq!(
        super::resolve_pre_delay_ms(&options, Some("Scriber - Notepad")),
        80
    );
}

#[test]
fn expected_foreground_title_requires_exact_match_when_present() {
    let options = super::parse_inject_text_options(&json!({
        "text": "hello",
        "dispatch": "ctrlV",
        "expectedForegroundTitle": "Scriber Hot Path Text Target",
    }))
    .unwrap();

    assert!(super::foreground_title_matches_expected(
        &options,
        Some("Scriber Hot Path Text Target")
    ));
    assert!(!super::foreground_title_matches_expected(
        &options,
        Some("Codex")
    ));
    assert!(!super::foreground_title_matches_expected(&options, None));

    let options_without_target = super::parse_inject_text_options(&json!({
        "text": "hello",
        "dispatch": "ctrlV",
    }))
    .unwrap();
    assert!(super::foreground_title_matches_expected(
        &options_without_target,
        Some("Codex")
    ));
}

#[test]
fn parse_audio_probe_options_clamps_and_normalizes_payload() {
    let payload = json!({
        "sampleRate": 999_999,
        "channels": 64,
        "blockSize": 99_999,
        "devicePreference": "default-capture-device-with-a-longer-than-needed-label",
        "portAudioLabel": "Default Mic, Windows WASAPI",
        "nativeEndpointIdHash": "endpoint-hash",
    });

    let options = super::parse_audio_probe_options(&payload).unwrap();

    assert_eq!(options.requested_sample_rate, 192_000);
    assert_eq!(options.requested_channels, 16);
    assert_eq!(options.block_size, 16_384);
    assert_eq!(options.port_audio_label, "Default Mic, Windows WASAPI");
    assert_eq!(options.native_endpoint_id_hash, "endpoint-hash");
    assert!(options
        .device_preference
        .starts_with("default-capture-device"));
}

#[test]
fn parse_audio_probe_options_rejects_non_object_payload() {
    let err = super::parse_audio_probe_options(&json!("bad")).unwrap_err();

    assert_eq!(err.code, "invalidPayload");
}

#[test]
fn parse_audio_capture_start_options_clamps_payload() {
    let payload = json!({
        "sampleRate": 999_999,
        "channels": 32,
        "blockSize": 99_999,
        "devicePreference": "default-capture-device-with-a-longer-than-needed-label",
        "prebufferMs": 999_999,
    });

    let options = super::parse_audio_capture_start_options(&payload).unwrap();

    assert_eq!(options.sample_rate, 192_000);
    assert_eq!(options.channels, 16);
    assert_eq!(options.block_size, 16_384);
    assert_eq!(options.prebuffer_ms, 6_000);
    assert_eq!(options.native_endpoint_id_hash, "");
    assert!(options
        .device_preference
        .starts_with("default-capture-device"));
    assert!(!options.provider_replay_fixture_exact_end);
    assert!(options.audio_preparation.is_null());
}

#[test]
fn provider_replay_fixture_exact_end_is_strict_and_capture_only() {
    let options = super::parse_audio_capture_start_options(&json!({
        "providerReplayFixtureExactEnd": true,
    }))
    .unwrap();

    assert!(options.provider_replay_fixture_exact_end);
    assert_eq!(
        super::audio_capture_start_sidecar_payload(&options)["providerReplayFixtureExactEnd"],
        true
    );
    assert!(super::audio_prewarm_start_sidecar_payload(&options)
        .get("providerReplayFixtureExactEnd")
        .is_none());

    for invalid in [json!(null), json!(1), json!("true")] {
        let error = super::parse_audio_capture_start_options(&json!({
            "providerReplayFixtureExactEnd": invalid,
        }))
        .unwrap_err();
        assert_eq!(error.code, "invalidPayload");
        assert_eq!(
            error.reason,
            "providerReplayFixtureExactEnd must be a boolean"
        );
    }
}

#[test]
fn parse_audio_capture_start_options_rejects_and_redacts_unknown_preparation_fields() {
    let payload = json!({
        "sampleRate": 16_000,
        "channels": 1,
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_virtual",
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 8,
            "maxPcmBytes": 32_000,
            "providerSecret": "must-not-cross-the-sidecar-boundary",
        },
    });

    let error = super::parse_audio_capture_start_options(&payload).unwrap_err();

    assert_eq!(error.code, "unsupportedAudioPreparation");
    assert_eq!(error.reason, "audioPreparationUnknownField");
    assert!(!error.payload.to_string().contains("providerSecret"));
    assert!(!error
        .payload
        .to_string()
        .contains("must-not-cross-the-sidecar-boundary"));
}

// Test the IPC contract independently of an installed worker, real input
// hardware and the process-wide shutdown epoch exercised by parallel tests.
fn start_reply(error: Option<&str>, payload: serde_json::Value) -> super::AudioSidecarCallResult {
    super::AudioSidecarCallResult {
        success: error.is_none(),
        error_code: error.map(String::from),
        fallback_reason: None,
        payload,
        executable_available: error.is_none(),
        executable_path_hash: None,
        pid: None,
    }
}

#[test]
fn shell_ipc_audio_capture_start_returns_explicit_unavailable() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r-audio-start",
        "command": "audioCaptureStart",
        "token": "secret",
        "payload": {
            "sampleRate": 16000,
            "channels": 1,
            "blockSize": 512,
            "devicePreference": "default",
            "prebufferMs": 0,
            "prewarmId": "prewarm-adopt-1",
        }
    })
    .to_string();

    let response =
        super::handle_shell_ipc_request_unchecked(&request, "secret", |command, args| {
            assert_eq!(command, "captureStart");
            assert_eq!(args["prewarmId"], "prewarm-adopt-1");
            start_reply(Some("audioCaptureUnavailable"), json!({}))
        });
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["requestId"], "r-audio-start");
    assert_eq!(value["success"], false);
    assert_eq!(value["errorCode"], "audioCaptureUnavailable");
    assert_eq!(value["payload"]["engine"], "rust-wasapi");
    assert_eq!(
        value["payload"]["requestedFormat"]["prewarmId"],
        "prewarm-adopt-1"
    );
    assert_eq!(
        value["payload"]["frameProtocol"]["sampleFormat"],
        "pcm_i16_le"
    );
}

#[test]
fn shell_ipc_audio_prewarm_start_returns_explicit_status() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r-audio-prewarm-start",
        "command": "audioPrewarmStart",
        "token": "secret",
        "payload": {
            "sampleRate": 16000,
            "channels": 1,
            "blockSize": 512,
            "devicePreference": "default",
            "prebufferMs": 400,
        }
    })
    .to_string();

    for error in [
        None,
        Some("audioPrewarmUnavailable"),
        Some("unknownCommand"),
        Some("audioLifecycleStartInvalidated"),
    ] {
        let response =
            super::handle_shell_ipc_request_unchecked(&request, "secret", |command, args| {
                assert_eq!(command, "prewarmStart");
                assert_eq!(args["prebufferMs"], 400);
                if error.is_none() {
                    start_reply(
                        None,
                        json!({"prewarmAvailable": true, "prewarmId": "warm-1"}),
                    )
                } else {
                    start_reply(error, json!({}))
                }
            });
        let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
        assert_eq!(value["requestId"], "r-audio-prewarm-start");
        assert_eq!(value["success"], error.is_none());
        assert_eq!(
            value["errorCode"].as_str().unwrap_or_default(),
            error.unwrap_or_default()
        );
        if error.is_none() {
            assert_eq!(value["payload"]["prewarmAvailable"], true);
            assert_eq!(value["payload"]["prewarmId"], "warm-1");
        }
        assert_eq!(value["payload"]["engine"], "rust-wasapi");
        assert_eq!(value["payload"]["requestedFormat"]["prebufferMs"], 400);
        assert_eq!(
            value["payload"]["frameProtocol"]["sampleFormat"],
            "pcm_i16_le"
        );
    }
}

#[test]
fn audio_capture_shell_payload_exposes_sidecar_stream_contract_top_level() {
    let options = super::AudioCaptureStartOptions {
        sample_rate: 16_000,
        channels: 1,
        block_size: 512,
        device_preference: "default".to_string(),
        port_audio_label: "Default Mic, Windows WASAPI".to_string(),
        native_endpoint_id_hash: "endpoint-hash".to_string(),
        prebuffer_ms: 0,
        prewarm_id: "prewarm-1".to_string(),
        provider_replay_fixture_exact_end: false,
        audio_preparation: json!({
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_virtual",
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 64,
            "maxPcmBytes": 1_048_576,
        }),
    };
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "streamId": "stream-1",
            "framePipe": r"\\.\pipe\scriber-audio-test",
            "sampleRate": 16_000,
            "channels": 1,
            "captureChannels": 1,
            "sampleFormat": "pcm_i16_le",
            "requestedFormat": {
                "sampleRate": 16_000,
                "channels": 1,
                "blockSize": 512,
                "devicePreference": "default",
                "portAudioLabel": "Default Mic, Windows WASAPI",
                "nativeEndpointIdHash": "endpoint-hash",
                "prebufferMs": 0,
                "prewarmId": "prewarm-1",
                "audioPreparation": {
                    "schemaVersion": "1",
                    "format": "wav_pcm16",
                    "implementation": "wav_pcm16_virtual",
                    "sampleRate": 16_000,
                    "channels": 1,
                    "bitsPerSample": 16,
                    "queueCapacityFrames": 64,
                    "maxPcmBytes": 1_048_576,
                },
            },
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(1234),
    };

    let payload = super::audio_capture_shell_payload(&options, result.payload.clone(), &result);

    assert_eq!(payload["streamId"], "stream-1");
    assert_eq!(payload["framePipe"], r"\\.\pipe\scriber-audio-test");
    assert_eq!(payload["sampleFormat"], "pcm_i16_le");
    assert_eq!(
        payload["requestedFormat"]["portAudioLabel"],
        "Default Mic, Windows WASAPI"
    );
    assert_eq!(
        payload["requestedFormat"]["nativeEndpointIdHash"],
        "endpoint-hash"
    );
    assert_eq!(payload["requestedFormat"]["prewarmId"], "prewarm-1");
    assert_eq!(
        payload["requestedFormat"]["audioPreparation"]["implementation"],
        "wav_pcm16_virtual"
    );
    assert_eq!(payload["sidecar"]["pid"], 1234);
    assert_eq!(payload["sidecarPayload"]["streamId"], "stream-1");
}

#[test]
fn rejected_audio_preparation_is_not_echoed_across_shell_response() {
    let options = super::AudioCaptureStartOptions {
        sample_rate: 16_000,
        channels: 1,
        block_size: 512,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 0,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        audio_preparation: json!({
            "implementation": "unknown",
            "providerSecret": "must-not-be-reflected",
        }),
    };
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: false,
        error_code: Some("unsupportedAudioPreparation".to_string()),
        fallback_reason: Some("audioPreparationUnknownField".to_string()),
        payload: json!({
            "captureAvailable": false,
            "audioPreparation": {"schemaVersion": "1"},
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(1234),
    };

    let payload = super::audio_capture_shell_payload(&options, result.payload.clone(), &result);

    assert!(payload["requestedFormat"]["audioPreparation"].is_null());
    assert!(!payload.to_string().contains("must-not-be-reflected"));
    assert!(!payload.to_string().contains("providerSecret"));
}

#[test]
fn audio_prewarm_stop_shell_payload_preserves_sidecar_health_fields() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "stopped": true,
            "prewarmId": "prewarm-1",
            "reason": "prewarmStop",
            "totalBlocksObserved": 8,
            "bufferedAudioFrames": 2048,
            "prewarmError": null,
            "sidecarUptimeMs": 123,
            "exitStatus": 0,
            "sidecarKilledAfterTimeout": false,
            "sidecarWaitError": null,
            "sidecarPid": 9876,
            "captureArtifact": {
                "leaseId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "path": r"C:\private\aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.wav",
            },
            "audioPreparation": {
                "state": "ready",
                "artifact": {
                    "leaseId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "path": r"C:\private\aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.wav",
                },
            },
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(9876),
    };

    let payload = super::audio_prewarm_stop_shell_payload(result.payload.clone(), &result);

    assert_eq!(payload["engine"], "rust-wasapi");
    assert_eq!(payload["stopped"], true);
    assert_eq!(payload["prewarmId"], "prewarm-1");
    assert_eq!(payload["totalBlocksObserved"], 8);
    assert_eq!(payload["bufferedAudioFrames"], 2048);
    assert_eq!(payload["sidecarUptimeMs"], 123);
    assert_eq!(payload["exitStatus"], 0);
    assert_eq!(payload["sidecarKilledAfterTimeout"], false);
    assert!(payload["sidecarWaitError"].is_null());
    assert_eq!(payload["sidecar"]["pid"], 9876);
    assert_eq!(payload["sidecarPayload"]["prewarmId"], "prewarm-1");
}

#[test]
fn audio_prewarm_status_shell_payload_preserves_status_fields() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "active": true,
            "prewarmId": "prewarm-1",
            "reason": "active",
            "bufferedBlocks": 3,
            "bufferedAudioFrames": 480,
            "sidecarPid": 9876,
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(9876),
    };

    let payload = super::audio_prewarm_status_shell_payload(result.payload.clone(), &result);

    assert_eq!(payload["engine"], "rust-wasapi");
    assert_eq!(payload["active"], true);
    assert_eq!(payload["prewarmId"], "prewarm-1");
    assert_eq!(payload["reason"], "active");
    assert_eq!(payload["bufferedBlocks"], 3);
    assert_eq!(payload["bufferedAudioFrames"], 480);
    assert_eq!(payload["sidecar"]["pid"], 9876);
    assert_eq!(payload["sidecarPayload"]["prewarmId"], "prewarm-1");
}

#[test]
fn audio_capture_stop_shell_payload_preserves_sidecar_health_fields() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "stopped": true,
            "streamId": "stream-1",
            "reason": "captureStop",
            "connected": true,
            "framesWritten": 42,
            "bytesWritten": 13_440,
            "writerError": null,
            "sidecarUptimeMs": 123,
            "exitStatus": 0,
            "sidecarKilledAfterTimeout": false,
            "sidecarWaitError": null,
            "sidecarPid": 9876,
            "captureArtifact": {
                "schemaVersion": "1",
                "leaseId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "path": "private-shell-owned-path.wav",
            },
            "audioPreparation": {
                "implementation": "wav_pcm16_file_v1",
                "artifact": {
                    "leaseId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "path": "private-shell-owned-path.wav",
                },
            },
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(9876),
    };

    let payload = super::audio_capture_stop_shell_payload(result.payload.clone(), &result);

    assert_eq!(payload["engine"], "rust-wasapi");
    assert_eq!(payload["stopped"], true);
    assert_eq!(payload["framesWritten"], 42);
    assert_eq!(payload["bytesWritten"], 13_440);
    assert_eq!(payload["sidecarUptimeMs"], 123);
    assert_eq!(payload["exitStatus"], 0);
    assert_eq!(payload["sidecarKilledAfterTimeout"], false);
    assert!(payload["sidecarWaitError"].is_null());
    assert_eq!(payload["sidecar"]["pid"], 9876);
    assert_eq!(payload["sidecarPayload"]["streamId"], "stream-1");
    assert_eq!(
        payload["captureArtifact"]["leaseId"],
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    );
    assert!(payload["sidecarPayload"].get("captureArtifact").is_none());
    assert!(payload["sidecarPayload"]["audioPreparation"]
        .get("artifact")
        .is_none());
}

#[test]
fn audio_capture_stop_response_propagates_sidecar_failure() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: false,
        error_code: Some("audioSidecarResponseTimeout".to_string()),
        fallback_reason: Some("capture stop timed out".to_string()),
        payload: json!({
            "stopped": false,
            "streamId": "stream-1",
            "reason": "responseTimeout",
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(9876),
    };
    let payload = super::audio_capture_stop_shell_payload(result.payload.clone(), &result);

    let response = super::audio_sidecar_result_response_line(
        "capture-stop-failed",
        Instant::now(),
        payload,
        &result,
    );
    let response: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "audioSidecarResponseTimeout");
    assert_eq!(response["fallbackReason"], "capture stop timed out");
    assert_eq!(response["payload"]["stopped"], false);
    assert_eq!(
        response["payload"]["sidecar"]["errorCode"],
        "audioSidecarResponseTimeout"
    );
}

#[test]
fn meeting_audio_stop_response_propagates_sidecar_failure() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: false,
        error_code: Some("audioSidecarWriteFailed".to_string()),
        fallback_reason: Some("meeting stop transport failed".to_string()),
        payload: json!({
            "stopped": false,
            "meetingCaptureId": "meeting-1",
            "reason": "transportFailure",
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(9876),
    };
    let payload = super::meeting_audio_stop_shell_payload("meeting-1", &result);

    let response = super::audio_sidecar_result_response_line(
        "meeting-stop-failed",
        Instant::now(),
        payload,
        &result,
    );
    let response: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "audioSidecarWriteFailed");
    assert_eq!(response["fallbackReason"], "meeting stop transport failed");
    assert_eq!(response["payload"]["stopped"], false);
    assert_eq!(response["payload"]["sidecar"]["reason"], "transportFailure");
    assert_eq!(
        response["payload"]["sidecarStatus"]["errorCode"],
        "audioSidecarWriteFailed"
    );
}

#[test]
fn meeting_audio_status_failure_is_not_reported_as_normal_inactive() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: false,
        error_code: Some("audioSidecarResponseTimeout".to_string()),
        fallback_reason: Some("meeting status timed out".to_string()),
        payload: json!({
            "active": false,
            "meetingCaptureId": "meeting-1",
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: Some(9876),
    };
    let payload = super::meeting_audio_status_shell_payload("meeting-1", &result);

    assert_eq!(payload["active"], false);
    assert_eq!(payload["reason"], "audioSidecarResponseTimeout");
    assert_ne!(payload["reason"], "meetingCaptureSourceInactive");
    assert_eq!(
        payload["sidecarStatus"]["errorCode"],
        "audioSidecarResponseTimeout"
    );

    let response = super::audio_sidecar_result_response_line(
        "meeting-status-failed",
        Instant::now(),
        payload,
        &result,
    );
    let response: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "audioSidecarResponseTimeout");
    assert_eq!(response["fallbackReason"], "meeting status timed out");
}

#[test]
fn meeting_audio_status_preserves_normal_inactive_sidecar_reason() {
    let result = crate::audio_sidecar_client::AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "active": false,
            "meetingCaptureId": "meeting-1",
            "reason": "noActiveMeetingCapture",
        }),
        executable_available: true,
        executable_path_hash: Some("hash".to_string()),
        pid: None,
    };

    let payload = super::meeting_audio_status_shell_payload("meeting-1", &result);

    assert_eq!(payload["active"], false);
    assert_eq!(payload["reason"], "noActiveMeetingCapture");
    assert!(payload["sidecarStatus"]["errorCode"].is_null());
}

#[test]
fn shell_ipc_audio_capture_stop_is_idempotent_until_sidecar_exists() {
    let request = json!({
        "apiVersion": API_VERSION,
        "requestId": "r-audio-stop",
        "command": "audioCaptureStop",
        "token": "secret",
        "payload": {
            "streamId": "stream-1",
        }
    })
    .to_string();

    let response = handle_shell_ipc_request(&request, "secret");
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();

    assert_eq!(value["requestId"], "r-audio-stop");
    assert_eq!(value["success"], true);
    assert_eq!(value["payload"]["stopped"], false);
    assert!(
        matches!(
            value["payload"]["reason"].as_str(),
            Some("noRustAudioSidecar" | "noActiveCapture")
        ),
        "unexpected stop reason: {}",
        value["payload"]["reason"]
    );
}

#[test]
fn parse_inject_text_options_rejects_embedded_nul() {
    let payload = json!({
        "text": "hello\u{0}world",
        "dispatch": "ctrlV",
    });

    let err = super::parse_inject_text_options(&payload).unwrap_err();

    assert_eq!(err.code, "invalidPayload");
}

#[test]
fn inject_text_byte_budget_fits_inside_request_budget_with_overhead() {
    let inject_budget = super::MAX_INJECT_TEXT_BYTES;
    let request_budget = super::MAX_REQUEST_BYTES;
    assert!(inject_budget + 8192 < request_budget);
}

#[cfg(windows)]
#[test]
fn shell_ipc_pipe_read_accepts_message_mode_partial_chunks() {
    use windows_sys::Win32::Foundation::ERROR_MORE_DATA;

    assert_eq!(
        super::pipe_read_chunk_status(0, 4096, ERROR_MORE_DATA).unwrap(),
        super::PipeReadChunkStatus::MoreData
    );
    assert_eq!(
        super::pipe_read_chunk_status(1, 128, 0).unwrap(),
        super::PipeReadChunkStatus::Complete
    );
    assert_eq!(
        super::pipe_read_chunk_status(1, 0, 0).unwrap(),
        super::PipeReadChunkStatus::Finished
    );
    assert!(super::pipe_read_chunk_status(0, 0, ERROR_MORE_DATA).is_err());
}

#[test]
fn deadline_budget_rejects_side_effect_when_remaining_time_is_too_short() {
    let payload = json!({
        "text": "hello",
        "dispatch": "ctrlV",
        "deadlineMs": 1,
    });
    let options = super::parse_inject_text_options(&payload).unwrap();

    let err = super::ensure_deadline_budget(
        &options,
        Instant::now() - std::time::Duration::from_millis(2),
        25,
        "deadlineBeforeSet",
        || json!({"partial": true}),
    )
    .unwrap_err();

    assert_eq!(err.code, "deadlineBeforeSet");
    assert_eq!(err.payload["partial"], true);
}

#[test]
fn inject_response_payload_reports_deadline_budget() {
    let options = super::InjectTextOptions {
        text: "hello".to_string(),
        expected_foreground_title: "Scriber Hot Path Text Target".to_string(),
        restore_clipboard: true,
        restore_delay_ms: 1500,
        pre_delay_ms: 80,
        pre_delay_mode: "auto".to_string(),
        dispatch: "ctrlV".to_string(),
        max_clipboard_retries: 5,
        clipboard_retry_delay_ms: 5,
        deadline_ms: 2000,
    };

    let payload = super::inject_response_payload(
        &options,
        &["clipboard_set", "paste"],
        80,
        Some(1.0),
        Some(2.0),
        Some(3.0),
        10.0,
        json!({
            "scheduled": true,
            "attempted": false,
            "succeeded": null,
            "skippedReason": "scheduled",
            "errorCode": null,
        }),
        &json!({"available": false}),
        &json!({"available": false}),
    );

    assert_eq!(payload["deadlineMs"], 2000);
    assert_eq!(
        payload["expectedForegroundTitleHash"],
        super::hash_sensitive_identifier("Scriber Hot Path Text Target")
    );
}

#[test]
fn response_line_is_newline_delimited_json() {
    let response = response_line("r4", true, "", "", Instant::now(), json!({"ok": true}));

    assert!(response.ends_with('\n'));
    let value: serde_json::Value = serde_json::from_str(response.trim()).unwrap();
    assert_eq!(value["apiVersion"], API_VERSION);
    assert_eq!(value["requestId"], "r4");
    assert!(value["timingsMs"]["total"].as_f64().unwrap() >= 0.0);
}
