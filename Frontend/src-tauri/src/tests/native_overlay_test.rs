use super::*;

#[test]
fn overlay_position_centers_above_work_area_bottom() {
    let (x, y) = overlay_position_for_work_area(
        0.0,
        0.0,
        1920.0,
        1040.0,
        OVERLAY_WIDTH,
        OVERLAY_HEIGHT,
        OVERLAY_BOTTOM_MARGIN,
    );
    assert_eq!((x, y), (838.0, 956.0));
}

#[test]
fn overlay_mode_validation_accepts_known_modes() {
    assert_eq!(normalize_overlay_mode("Recording").unwrap(), "recording");
    assert_eq!(
        normalize_overlay_mode("transcribing").unwrap(),
        "transcribing"
    );
    assert!(normalize_overlay_mode("floating").is_err());
}

#[test]
fn fallback_notification_copy_is_localized_and_uses_product_model_names() {
    assert_eq!(
        fallback_notification_copy(
            "cerebras/gemma-4-31b",
            "minimax/minimax-m3:nitro",
            crate::UiLocale::De,
        ),
        (
            "Fallback-Modell verwendet".to_string(),
            "Scriber hat für dieses Diktat MiniMax M3 statt Gemma 4 31B verwendet.".to_string(),
        )
    );
    assert_eq!(
        fallback_notification_copy(
            "cerebras/gemma-4-31b",
            "z-ai/glm-5.3-flash",
            crate::UiLocale::En,
        ),
        (
            "Fallback model used".to_string(),
            "Scriber used GLM 5.3 Flash instead of Gemma 4 31B for this dictation.".to_string(),
        )
    );
}

#[test]
fn fallback_notification_rejects_unbounded_or_unsafe_models() {
    assert!(fallback_notification_model(&json!({ "model": "" }), "model").is_err());
    assert!(
        fallback_notification_model(&json!({ "model": "safe/model\nsecret" }), "model").is_err()
    );
    assert!(fallback_notification_model(&json!({ "model": "x".repeat(161) }), "model").is_err());
    assert_eq!(
        fallback_notification_model(&json!({ "model": "z-ai/glm-5.3-flash:nitro" }), "model")
            .unwrap(),
        "z-ai/glm-5.3-flash:nitro"
    );
}

#[test]
fn fallback_notification_rejects_unbounded_or_unsafe_event_ids() {
    assert!(fallback_notification_event_id(&json!({ "eventId": "" })).is_err());
    assert!(fallback_notification_event_id(&json!({ "eventId": "fallback\nsecret" })).is_err());
    assert!(fallback_notification_event_id(&json!({ "eventId": "x".repeat(201) })).is_err());
    assert_eq!(
        fallback_notification_event_id(&json!({ "eventId": "post-processing-fallback:session-1" }))
            .unwrap(),
        "post-processing-fallback:session-1"
    );
}

#[test]
fn fallback_notification_history_deduplicates_and_evicts_oldest_event() {
    let mut history = FallbackNotificationHistory::default();
    history.record("event-0".to_string());
    history.record("event-0".to_string());
    assert_eq!(history.accepted_events.len(), 1);

    for index in 1..=MAX_FALLBACK_NOTIFICATION_EVENTS {
        history.record(format!("event-{index}"));
    }

    assert_eq!(
        history.accepted_events.len(),
        MAX_FALLBACK_NOTIFICATION_EVENTS
    );
    assert!(!history.contains("event-0"));
    assert!(history.contains("event-1"));
    assert!(history.contains(&format!("event-{MAX_FALLBACK_NOTIFICATION_EVENTS}")));
}

#[test]
fn only_window_mutations_require_the_tauri_ui_thread() {
    assert!(overlay_command_requires_ui_thread("overlayPrepare"));
    assert!(overlay_command_requires_ui_thread("overlayShow"));
    assert!(overlay_command_requires_ui_thread("overlayHide"));
    assert!(!overlay_command_requires_ui_thread("overlayAudioLevel"));
    assert!(!overlay_command_requires_ui_thread("overlayStatus"));
}

#[test]
fn renderer_ready_handshake_returns_authoritative_snapshot() {
    let _lane = overlay_mutation_lock();
    update_state(|state| {
        state.mode = "recording".to_string();
        state.visible = true;
        state.renderer_ready = false;
    });

    let status = mark_renderer_ready();

    assert_eq!(status["mode"], "recording");
    assert_eq!(status["visible"], true);
    assert_eq!(status["rendererReady"], true);
}

#[test]
fn preview_cleanup_cannot_hide_backend_takeover_or_a_new_preview() {
    let _lane = overlay_mutation_lock();
    hide_overlay().unwrap();
    let id = uuid::Uuid::new_v4().to_string();
    let preview = show_overlay(&json!({"mode": "initializing", "previewId": id})).unwrap();
    let revision = preview["revision"].as_u64().unwrap();
    assert_eq!(preview["previewApplied"], true);
    // Even an initializing backend transition claims the preview's ownership.
    show_overlay(&json!({"mode": "initializing"})).unwrap();
    let retained = hide_overlay_if_current(&json!({"expectedPreviewId": id})).unwrap();
    assert_eq!(retained["visible"], true);
    assert!(retained["revision"].as_u64().unwrap() > revision);
    show_overlay(&json!({"mode": "recording"})).unwrap();
    let retained = hide_overlay_if_current(&json!({"expectedPreviewId": id})).unwrap();
    assert_eq!(retained["mode"], "recording");
    // A delayed optimistic preview also cannot replace a current recording.
    let skipped = show_overlay(
        &json!({"mode": "initializing", "previewId": uuid::Uuid::new_v4().to_string()}),
    )
    .unwrap();
    assert_eq!(skipped["previewApplied"], false);
    assert_eq!(skipped["mode"], "recording");
    hide_overlay().unwrap();
    let newer = show_overlay(
        &json!({"mode": "initializing", "previewId": uuid::Uuid::new_v4().to_string()}),
    )
    .unwrap();
    hide_overlay_if_current(&json!({"expectedPreviewId": id})).unwrap();
    assert_eq!(status_payload()["revision"], newer["revision"]);
    assert_eq!(status_payload()["visible"], true);
    hide_overlay().unwrap();
}

#[test]
fn preview_failure_hides_only_its_own_initializing_revision() {
    let _lane = overlay_mutation_lock();
    hide_overlay().unwrap();
    let id = uuid::Uuid::new_v4().to_string();
    show_overlay(&json!({"mode": "initializing", "previewId": id})).unwrap();
    let hidden = hide_overlay_if_current(&json!({"expectedPreviewId": id})).unwrap();
    assert_eq!(hidden["mode"], "hidden");
    assert_eq!(hidden["visible"], false);
    assert!(hide_overlay_if_current(&json!({"expectedPreviewId": "invalid"})).is_err());
    assert!(show_overlay(&json!({"previewId": "not-an-id"})).is_err());
}

#[test]
fn backend_cleanup_cannot_hide_a_successor_during_initialization() {
    let _lane = overlay_mutation_lock();
    hide_overlay().unwrap();
    let first = uuid::Uuid::new_v4().to_string();
    let second = uuid::Uuid::new_v4().to_string();
    show_overlay(&json!({"mode": "transcribing", "ownerId": first})).unwrap();
    for mode in ["initializing", "recording"] {
        let successor = show_overlay(&json!({"mode": mode, "ownerId": second})).unwrap();
        let retained = hide_overlay_if_current(&json!({"expectedOwnerId": first})).unwrap();
        assert_eq!(retained["mode"], mode);
        assert_eq!(retained["visible"], true);
        assert_eq!(retained["ownerId"], second);
        assert_eq!(retained["revision"], successor["revision"]);
    }
    let hidden = hide_overlay_if_current(&json!({"expectedOwnerId": second})).unwrap();
    assert_eq!(hidden["visible"], false);
    assert!(hidden["ownerId"].is_null());
    assert!(hide_overlay_if_current(&json!({"expectedOwnerId": "invalid"})).is_err());
    assert!(show_overlay(&json!({"ownerId": "invalid"})).is_err());
}

#[test]
fn backend_hide_retry_preserves_a_new_shell_preview_and_unowned_shutdown_still_hides() {
    let _lane = overlay_mutation_lock();
    hide_overlay().unwrap();
    let owner = uuid::Uuid::new_v4().to_string();
    show_overlay(&json!({"mode": "recording", "ownerId": owner})).unwrap();
    hide_overlay_if_current(&json!({"expectedOwnerId": owner})).unwrap();
    // The hide's reply was lost; another hotkey has already shown a preview.
    let preview = show_overlay(
        &json!({"mode": "initializing", "previewId": uuid::Uuid::new_v4().to_string()}),
    )
    .unwrap();
    let retained = hide_overlay_if_current(&json!({"expectedOwnerId": owner})).unwrap();
    assert_eq!(retained["visible"], true);
    assert_eq!(retained["revision"], preview["revision"]);
    assert!(retained["ownerId"].is_null());
    assert_eq!(
        hide_overlay_if_current(&json!({})).unwrap()["visible"],
        false
    );
}

#[test]
fn error_overlay_retains_category_and_yields_to_a_new_hotkey_preview() {
    let _lane = overlay_mutation_lock();
    hide_overlay().unwrap();
    let owner = uuid::Uuid::new_v4().to_string();
    let shown = show_overlay(&json!({
        "mode": "error",
        "ownerId": owner,
        "errorCategory": "transient_network",
    }))
    .unwrap();
    assert_eq!(shown["mode"], "error");
    assert_eq!(shown["visible"], true);
    assert_eq!(shown["errorCategory"], "transient_network");

    // A new hotkey preview must replace a terminal error pill immediately.
    let preview_id = uuid::Uuid::new_v4().to_string();
    let preview = show_overlay(&json!({
        "mode": "initializing",
        "previewId": preview_id,
    }))
    .unwrap();
    assert_eq!(preview["previewApplied"], true);
    assert_eq!(preview["mode"], "initializing");
    assert!(preview["errorCategory"].is_null());

    // The previous error's delayed auto-hide must not hide the new preview.
    let retained = hide_overlay_if_current(&json!({"expectedOwnerId": owner})).unwrap();
    assert_eq!(retained["visible"], true);
    assert_eq!(retained["mode"], "initializing");
    hide_overlay().unwrap();
}

#[test]
fn live_mic_error_notification_validates_payload_and_localizes_copy() {
    assert!(show_live_mic_error_notification(&json!({
        "eventId": "live-mic-error:session-1",
        "category": "not_a_real_category",
    }))
    .is_err());

    let (de_title, de_body) =
        live_mic_error_notification_copy("transient_network", crate::UiLocale::De);
    assert_eq!(de_title, "Diktat fehlgeschlagen");
    assert!(de_body.contains("Internetverbindung"));

    let (en_title, en_body) =
        live_mic_error_notification_copy("transient_network", crate::UiLocale::En);
    assert_eq!(en_title, "Dictation failed");
    assert!(en_body.contains("internet connection"));
}

#[test]
fn dictation_insertion_notices_offer_localized_recovery_from_history() {
    for reason in [
        "target_changed",
        "target_unavailable",
        "clipboard_changed",
        "insertion_unconfirmed",
        "method_unsupported",
    ] {
        let payload = json!({ "reason": reason });
        let (de_title, de_body) =
            dictation_insertion_skipped_copy(&payload, crate::UiLocale::De).unwrap();
        let (en_title, en_body) =
            dictation_insertion_skipped_copy(&payload, crate::UiLocale::En).unwrap();
        assert!(de_body.contains("Verlauf") && de_body.to_lowercase().contains("kopier"));
        assert!(en_body.contains("History") && en_body.to_lowercase().contains("copy"));
        match reason {
            "clipboard_changed" => {
                assert_eq!(de_title, "Diktat nicht eingefügt");
                assert!(de_body.contains("Zwischenablage"));
                assert_eq!(en_title, "Dictation not inserted");
                assert!(en_body.contains("clipboard changed"));
            }
            "insertion_unconfirmed" => {
                assert_eq!(de_title, "Einfügen nicht bestätigt");
                assert!(de_body.starts_with("Prüfe zuerst das Zielfenster"));
                assert!(de_body.contains("doppelt"));
                assert_eq!(en_title, "Insertion unconfirmed");
                assert!(en_body.starts_with("Check the target window first"));
                assert!(en_body.contains("twice"));
            }
            "method_unsupported" => {
                assert_eq!(de_title, "Diktat manuell einfügen");
                assert_eq!(en_title, "Paste your dictation manually");
            }
            _ => {
                assert_eq!(de_title, "Diktat nicht eingefügt");
                assert_eq!(en_title, "Dictation not inserted");
            }
        }
    }
}

#[test]
fn dictation_insertion_notices_reject_unknown_reasons_and_extra_fields() {
    for payload in [
        Value::Null,
        json!({}),
        json!(["target_changed"]),
        json!({ "reason": 1 }),
        json!({ "reason": "TARGET_CHANGED" }),
        json!({ "reason": " target_unavailable" }),
        json!({ "reason": "insertion_unconfirmed\nPRIVATE_TEXT" }),
        json!({ "reason": "unknown" }),
        json!({ "reason": "target_changed", "eventId": "PRIVATE_ID" }),
        json!({ "reason": "method_unsupported", "text": "PRIVATE_TEXT" }),
    ] {
        for locale in [crate::UiLocale::De, crate::UiLocale::En] {
            assert_eq!(
                dictation_insertion_skipped_copy(&payload, locale).unwrap_err(),
                "invalid dictation insertion notification"
            );
        }
    }
}

#[test]
fn overlay_prepare_and_show_persist_visualizer_style_and_bar_count() {
    let _lane = overlay_mutation_lock();
    hide_overlay().unwrap();

    let prepared = prepare_overlay(&json!({
        "mode": "initializing",
        "visualizerStyle": "blue_flame",
        "visualizerBarCount": 72,
    }))
    .unwrap();
    assert_eq!(prepared["visualizerStyle"], "blue_flame");
    assert_eq!(prepared["visualizerBarCount"], 72);

    // Hotkey preview without explicit style must retain the configured style.
    let preview = show_overlay(&json!({
        "mode": "initializing",
        "previewId": uuid::Uuid::new_v4().to_string(),
    }))
    .unwrap();
    assert_eq!(preview["visualizerStyle"], "blue_flame");
    assert_eq!(preview["visualizerBarCount"], 72);

    let energy = show_overlay(&json!({
        "mode": "recording",
        "visualizerStyle": "energy_wave",
        "visualizerBarCount": 200,
    }))
    .unwrap();
    assert_eq!(energy["visualizerStyle"], "energy_wave");
    assert_eq!(energy["visualizerBarCount"], 128);

    let wave = prepare_overlay(&json!({
        "mode": "initializing",
        "visualizerStyle": " Blue_Wave ",
    }))
    .unwrap();
    assert_eq!(wave["visualizerStyle"], "blue_wave");
    assert_eq!(wave["visualizerBarCount"], 128);

    assert!(prepare_overlay(&json!({
        "mode": "initializing",
        "visualizerStyle": "rainbow",
    }))
    .is_err());

    // Restore defaults so other tests observe predictable baseline state.
    prepare_overlay(&json!({
        "mode": "initializing",
        "visualizerStyle": "bars",
        "visualizerBarCount": 60,
    }))
    .unwrap();
    hide_overlay().unwrap();
}

#[test]
fn overlay_audio_level_does_not_block_on_overlay_mutation_lock() {
    use std::{sync::mpsc, thread, time::Duration};

    let _lane = overlay_mutation_lock();
    let (done_tx, done_rx) = mpsc::sync_channel(1);
    let worker = thread::spawn(move || {
        let result = handle_shell_command_now("overlayAudioLevel", &json!({"rms": 0.65}));
        let _ = done_tx.send(result);
    });

    let status = done_rx
        .recv_timeout(Duration::from_millis(250))
        .expect("overlayAudioLevel must not wait on overlay_mutation_lock")
        .expect("overlayAudioLevel should succeed");
    assert_eq!(status["lastRms"], 0.65);
    worker.join().unwrap();
}
