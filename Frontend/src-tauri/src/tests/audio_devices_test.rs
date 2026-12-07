use super::{
    native_device_events_mode_from_env, NativeDeviceEvent, NativeDeviceEventDebouncer,
    NativeDeviceEventsMode,
};
use std::time::{Duration, Instant};

#[test]
fn native_device_events_mode_accepts_documented_values() {
    assert_eq!(
        native_device_events_mode_from_env(None),
        NativeDeviceEventsMode::Auto
    );
    assert_eq!(
        native_device_events_mode_from_env(Some("auto")),
        NativeDeviceEventsMode::Auto
    );
    assert_eq!(
        native_device_events_mode_from_env(Some("0")),
        NativeDeviceEventsMode::Disabled
    );
    assert_eq!(
        native_device_events_mode_from_env(Some("false")),
        NativeDeviceEventsMode::Disabled
    );
    assert_eq!(
        native_device_events_mode_from_env(Some("1")),
        NativeDeviceEventsMode::Enabled
    );
    assert_eq!(
        native_device_events_mode_from_env(Some("enabled")),
        NativeDeviceEventsMode::Enabled
    );
}

#[test]
fn native_device_event_filters_render_flow() {
    let render = NativeDeviceEvent::new("device_added", "0", "console", "hash");
    let capture = NativeDeviceEvent::new("device_added", "1", "console", "hash");

    assert!(!render.should_forward());
    assert!(capture.should_forward());
}

#[test]
fn native_device_event_body_matches_backend_hint_contract() {
    let mut event =
        NativeDeviceEvent::new("default_device_changed", "capture", "console", "abc");
    event.native_timestamp_ms = 1234;

    let body = event.to_backend_hint_body();

    assert_eq!(body["source"], "tauri");
    assert_eq!(body["eventKind"], "default_device_changed");
    assert_eq!(body["flow"], "capture");
    assert_eq!(body["role"], "console");
    assert_eq!(body["endpointIdHash"], "abc");
    assert_eq!(body["forcePortAudioRefresh"], true);
    assert_eq!(body["nativeTimestampMs"], 1234);
}

#[test]
fn passive_audio_probe_payload_uses_redacted_contract_shape() {
    let options = super::PassiveAudioProbeOptions {
        requested_sample_rate: 16_000,
        requested_channels: 1,
        block_size: 512,
        device_preference: "default".to_string(),
        port_audio_label: "Default Mic, Windows WASAPI".to_string(),
        native_endpoint_id_hash: "abc123".to_string(),
    };

    let payload = super::passive_audio_probe_payload(
        &options,
        true,
        "",
        "",
        serde_json::json!({
            "endpointIdHash": "abc123",
            "selection": "default",
        }),
    );

    assert_eq!(payload["engine"], "rust-wasapi");
    assert_eq!(payload["probeKind"], "wasapi-passive");
    assert_eq!(payload["available"], true);
    assert_eq!(payload["endpointIdHash"], "abc123");
    assert_eq!(payload["requestedFormat"]["sampleRate"], 16_000);
    assert_eq!(
        payload["requestedFormat"]["portAudioLabel"],
        "Default Mic, Windows WASAPI"
    );
    assert_eq!(payload["requestedFormat"]["nativeEndpointIdHash"], "abc123");
    assert!(payload.get("endpointId").is_none());
}

#[test]
fn native_endpoint_inventory_payload_is_redacted() {
    let raw_endpoint = r"SWD\MMDEVAPI\{0.0.1.00000000}.{secret-capture-device}";
    let endpoint_hash = super::hash_endpoint_id(raw_endpoint);

    let payload = super::native_endpoint_inventory_payload(
        true,
        "",
        "",
        vec![
            serde_json::json!({
                "endpointIdHash": endpoint_hash,
                "friendlyName": "Default Mic",
                "flow": "capture",
                "state": "active",
                "isDefault": true,
                "defaultRoles": ["console"],
            }),
            serde_json::json!({
                "endpointIdHash": "render-hash",
                "friendlyName": "Default Speakers",
                "flow": "render",
                "state": "active",
                "isDefault": true,
                "defaultRoles": ["console"],
            }),
        ],
        Some(1),
        1.5,
    );

    assert_eq!(payload["source"], "rust-wasapi");
    assert_eq!(payload["inventoryKind"], "wasapi-capture-endpoints");
    assert_eq!(payload["available"], true);
    assert_eq!(payload["endpointCount"], 2);
    assert_eq!(payload["activeRenderEndpointCount"], 1);
    assert_eq!(payload["endpoints"][0]["endpointIdHash"], endpoint_hash);
    assert_eq!(payload["endpoints"][0]["friendlyName"], "Default Mic");
    assert_eq!(payload["endpoints"][1]["flow"], "render");
    assert!(payload["endpoints"][0].get("endpointId").is_none());
    assert!(!payload.to_string().contains(raw_endpoint));
}

#[test]
fn native_device_event_status_payload_reports_redacted_monitor_state() {
    let raw_endpoint = r"SWD\MMDEVAPI\{0.0.1.00000000}.{secret-capture-device}";
    let endpoint_hash = super::hash_endpoint_id(raw_endpoint);
    super::record_native_device_monitor_start(NativeDeviceEventsMode::Enabled, true, true);
    super::record_native_device_monitor_com_initialized();
    super::record_native_device_monitor_registered();
    let event = NativeDeviceEvent::new(
        "default_device_changed",
        "capture",
        "console",
        endpoint_hash.clone(),
    );
    super::record_native_device_monitor_event(&event, "emitted");
    super::record_native_device_event_post_result(
        &event,
        false,
        Some("backend unavailable".to_string()),
    );

    let payload = super::native_device_event_status_payload();
    let serialized = payload.to_string();

    assert_eq!(payload["source"], "tauri");
    assert_eq!(payload["monitorKind"], "wasapi-imm-notification");
    assert_eq!(payload["effectiveMode"], "enabled");
    assert_eq!(payload["registered"], true);
    assert_eq!(payload["comInitialized"], true);
    assert_eq!(payload["eventCount"], 1);
    assert_eq!(payload["emittedEventCount"], 1);
    assert_eq!(payload["postFailureCount"], 1);
    assert_eq!(payload["lastEvent"]["endpointIdHash"], endpoint_hash);
    assert!(!serialized.contains(raw_endpoint));
}

#[cfg(windows)]
#[test]
fn native_endpoint_inventory_runtime_payload_never_exposes_raw_ids() {
    let payload = super::collect_native_capture_endpoint_inventory().unwrap();

    assert_eq!(payload["source"], "rust-wasapi");
    assert_eq!(payload["inventoryKind"], "wasapi-capture-endpoints");
    assert!(payload["endpoints"].is_array());
    assert!(!payload.to_string().contains("SWD\\MMDEVAPI"));
}

#[cfg(not(windows))]
#[test]
fn passive_audio_probe_reports_unsupported_off_windows() {
    let payload =
        super::run_passive_audio_probe(super::PassiveAudioProbeOptions::default()).unwrap();

    assert_eq!(payload["available"], false);
    assert_eq!(payload["errorCode"], "unsupportedPlatform");
}

#[test]
fn native_device_event_debouncer_suppresses_immediate_duplicates() {
    let mut debouncer = NativeDeviceEventDebouncer::new();
    let now = Instant::now();
    let event = NativeDeviceEvent::new("device_added", "capture", "console", "abc");

    assert!(debouncer.should_emit(&event, now));
    assert!(!debouncer.should_emit(&event, now + Duration::from_millis(100)));
    assert!(debouncer.should_emit(&event, now + Duration::from_millis(600)));
}

#[test]
fn native_device_event_debouncer_allows_distinct_events_inside_window() {
    let mut debouncer = NativeDeviceEventDebouncer::new();
    let now = Instant::now();
    let first = NativeDeviceEvent::new("device_added", "capture", "console", "abc");
    let second = NativeDeviceEvent::new("device_removed", "capture", "console", "abc");

    assert!(debouncer.should_emit(&first, now));
    assert!(debouncer.should_emit(&second, now + Duration::from_millis(100)));
}

#[test]
fn endpoint_hash_is_stable_and_redacted() {
    let raw = r"SWD\MMDEVAPI\{0.0.1.00000000}.{capture-device}";
    let hashed = super::hash_endpoint_id(raw);

    assert_eq!(hashed, super::hash_endpoint_id(raw));
    assert_ne!(hashed, raw);
    assert_eq!(hashed.len(), 16);
    assert_eq!(super::hash_endpoint_id(""), "");
    assert_eq!(
        super::hash_endpoint_id(r"SWD\MMDEVAPI\{0.0.1.00000000}.{secret-device-guid}"),
        "e9a658ee3eff25fd"
    );
}

#[cfg(windows)]
#[test]
fn endpoint_id_flow_hint_matches_windows_mmdevice_pattern() {
    assert_eq!(
        super::flow_from_endpoint_id(r"SWD\MMDEVAPI\{0.0.0.00000000}.{render-device}"),
        "render"
    );
    assert_eq!(
        super::flow_from_endpoint_id(r"SWD\MMDEVAPI\{0.0.1.00000000}.{capture-device}"),
        "capture"
    );
    assert_eq!(super::flow_from_endpoint_id("unknown"), "unknown");
}
