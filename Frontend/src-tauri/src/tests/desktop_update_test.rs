use super::*;
use serde_json::json;
use std::cell::Cell;
use std::future::ready;
use std::sync::{Arc, Barrier};

mod minisign_fixture;

#[test]
fn tray_download_uses_real_plugin_signature_verification_before_handoff() {
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use tauri::test::{mock_builder, mock_context, noop_assets};

    crate::initialize_tls_crypto_provider();
    let mut context = mock_context(noop_assets());
    context.config_mut().plugins.0.insert(
        "updater".to_owned(),
        json!({
            "endpoints": ["https://example.invalid/latest.json"],
            "pubkey": STANDARD.encode(minisign_fixture::PUBLIC_KEY_TEXT),
            "windows": { "installMode": "quiet" }
        }),
    );
    let app = mock_builder()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .build(context)
        .unwrap();
    let updater = app
        .updater_builder()
        .no_proxy()
        .configure_client(|client| client.timeout(Duration::from_secs(5)))
        .build()
        .unwrap();
    let manifest = |version: &str| {
        json!({
            "version": version,
            "url": "https://example.invalid/package",
            "signature": STANDARD.encode(minisign_fixture::SIGNATURE)
        })
    };
    let current = app.package_info().version.to_string();
    assert!(updater
        .restore_update(manifest(&current))
        .unwrap()
        .is_none());
    // restore_update requires the signed version even if the updater's online
    // check also supports legacy signatures. Verify the untouched fixture
    // and prove that re-labelling it fails independently of byte corruption.
    let restored = |version: &str| updater.restore_update(manifest(version)).unwrap().unwrap();
    restored(minisign_fixture::VERSION).verify(b"test").unwrap();
    assert!(matches!(
        restored("3.0.0").verify(b"test"),
        Err(UpdateError::SignedVersionMismatch { .. })
    ));
    for (sample, version, expected) in [
        ("test", minisign_fixture::VERSION, Ok(())),
        (
            "tEst",
            minisign_fixture::VERSION,
            Err(Problem::Verification),
        ),
        ("test", "3.0.0", Err(Problem::Verification)),
    ] {
        // Only the fixture transport runs over loopback. The configured
        // release endpoint is never contacted and no installer is executed.
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let mut update = restored(version);
        update.download_url = format!("http://{}/fixture", listener.local_addr().unwrap())
            .parse()
            .unwrap();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut reader = BufReader::new(&stream);
            let mut line = String::new();
            while reader.read_line(&mut line).unwrap() > 0 && line != "\r\n" {
                line.clear();
            }
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\n{sample}"
            )
            .unwrap();
        });
        let handed_off = Cell::new(false);
        let result = async_runtime::block_on(guarded_install(
            || ready(Ok("stable".to_owned())),
            download(update),
            |(update, bytes)| {
                assert_eq!(bytes, b"test");
                update.verify(&bytes).unwrap();
                handed_off.set(true);
                ready(Ok(()))
            },
        ));
        assert_eq!(result, expected);
        assert_eq!(handed_off.get(), expected.is_ok());
        server.join().unwrap();
    }
}

#[test]
fn concurrent_webviews_and_native_tray_admit_one_install_and_only_the_owner_can_release() {
    let gate = Arc::new(TrayState::default());
    let ready = Arc::new(Barrier::new(9));
    let owners = [Owner::Main, Owner::TrayPanel, Owner::NativeTray];
    let threads: Vec<_> = (0..9)
        .map(|index| {
            let gate = Arc::clone(&gate);
            let ready = Arc::clone(&ready);
            std::thread::spawn(move || {
                let owner = owners[index % owners.len()];
                ready.wait();
                let mut admitted = false;
                gate.update(|state| admitted = state.try_begin(owner));
                admitted.then_some(owner)
            })
        })
        .collect();
    let admitted: Vec<_> = threads
        .into_iter()
        .filter_map(|t| t.join().unwrap())
        .collect();
    assert_eq!(admitted.len(), 1);
    let winner = admitted[0];
    for other in owners.into_iter().filter(|o| *o != winner) {
        let (status, changed) = gate.update(|state| {
            state.finish(other);
            assert!(!state.accepts_update_status(other, false));
            assert!(!state.accepts_update_status(other, true));
        });
        assert!(!changed && status.update_installing);
    }
    assert!(!gate.update(|s| s.finish(winner)).0.update_installing);
    assert!(gate.update(|s| assert!(s.try_begin(Owner::Main))).1);
}

#[test]
fn closing_the_main_window_cannot_abandon_a_tray_install_or_revive_stale_progress() {
    assert_eq!(Owner::for_window("overlay"), None);
    assert_eq!(Owner::for_window("main"), Some(Owner::Main));
    assert_eq!(Owner::for_window("tray-panel"), Some(Owner::TrayPanel));
    let mut state = TrayStatusInner::default();
    assert!(state.try_begin(Owner::NativeTray));
    state.finish(Owner::Main);
    state.finish(Owner::TrayPanel);
    assert!(!state.try_begin(Owner::Main));
    assert!(TrayStatus::from(&state).update_installing);
    state.finish(Owner::NativeTray);
    assert!(!state.accepts_update_status(Owner::Main, true));
    assert!(state.accepts_update_status(Owner::Main, false));
    assert!(state.try_begin(Owner::Main));
    state.finish(Owner::Main);
    assert!(state.try_begin(Owner::NativeTray));
}

#[test]
fn closing_while_busy_does_not_block_the_tray_after_idle_is_confirmed() {
    use crate::TrayMeetingState;
    let mut state = TrayStatusInner {
        recording_active: true,
        recording_mode: "cleanup".into(),
        meeting_state: Some(TrayMeetingState::Processing),
        ..Default::default()
    };
    let previous = TrayStatus::from(&state);
    assert!(!previous.idle_for_update());
    state.reconcile_idle(&previous);
    assert!(TrayStatus::from(&state).idle_for_update());
    state.apply_recording_status(true, Some("recording"));
    state.apply_recording_status(true, Some("meeting-starting"));
    state.reconcile_idle(&previous);
    assert!(state.recording_active);
    assert_eq!(state.recording_mode, "recording");
    assert_eq!(state.meeting_state, Some(TrayMeetingState::Starting));
}

#[test]
fn only_a_confirmed_idle_reply_from_the_supported_api_is_usable() {
    let revision = "ab".repeat(32);
    let valid = json!({"apiVersion":"1", "idle":true, "revision":revision});
    assert_eq!(idle_revision(&valid), Ok(revision.clone()));
    assert_eq!(
        idle_revision(&json!({"apiVersion":"1", "idle":false})),
        Err(Problem::Busy)
    );
    for malformed in [
        Value::Null,
        json!({"apiVersion":"1", "idle":true}),
        json!({"apiVersion":"1", "idle":true, "revision":"00"}),
        json!({"apiVersion":"1", "idle":true, "revision":"x".repeat(64)}),
        json!({"apiVersion":"1", "idle":"true", "revision":revision}),
        json!({"apiVersion":"2", "idle":true, "revision":revision}),
        json!({"idle":true, "revision":revision}),
    ] {
        assert_eq!(idle_revision(&malformed), Err(Problem::Unconfirmed));
    }
}

#[test]
fn native_install_checks_twice_and_only_hands_off_verified_bytes_from_the_same_idle_session() {
    use Problem::*;
    let idle = Ok("stable");
    for (before, download, after, expected, reads) in [
        (Err(Busy), Ok(42), idle, Err(Busy), 1),
        (Err(Unconfirmed), Ok(42), idle, Err(Unconfirmed), 1),
        (idle, Err(Network), idle, Err(Network), 1),
        (idle, Err(Verification), idle, Err(Verification), 1),
        (idle, Ok(42), Err(Busy), Err(Busy), 2),
        (idle, Ok(42), Err(Unconfirmed), Err(Unconfirmed), 2),
        (idle, Ok(42), Ok("another"), Err(Changed), 2),
        (idle, Ok(42), idle, Ok(()), 2),
    ] {
        let checked = Cell::new(0);
        let downloaded = Cell::new(false);
        let installed = Cell::new(false);
        let result = async_runtime::block_on(guarded_install(
            || {
                checked.set(checked.get() + 1);
                let current = if checked.get() == 1 { before } else { after };
                ready(current.map(str::to_owned))
            },
            async {
                assert_eq!(checked.get(), 1);
                downloaded.set(true);
                download
            },
            |bytes| {
                assert_eq!(checked.get(), 2);
                assert_eq!(bytes, 42);
                installed.set(true);
                ready(Ok(()))
            },
        ));
        assert_eq!(result, expected);
        assert_eq!(checked.get(), reads);
        assert_eq!(downloaded.get(), before.is_ok());
        assert_eq!(installed.get(), expected.is_ok());
    }
}

#[test]
fn progress_ignores_duplicate_percentages_and_never_promises_verification() {
    let mut progress = DownloadProgress::default();
    assert_eq!(progress.advance(123, None), None);
    assert_eq!(progress.advance(0, Some(0)), None);
    assert_eq!(progress.advance(1, Some(1000)), Some(12));
    assert_eq!(progress.advance(1, Some(1000)), None);
    assert_eq!(progress.advance(875, Some(1000)), Some(99));
    assert_eq!(progress.advance(1, Some(1000)), None);
}

#[test]
fn only_the_native_tray_callback_and_native_menu_dispatch_a_direct_install() {
    let source = include_str!("../lib.rs");
    assert!(source.contains("desktop_update::install_from_tray(&action_app)"));
    assert!(source.contains("MENU_ITEM_INSTALL_UPDATE => desktop_update::install_from_tray(app)"));
    assert!(!source.contains("/settings#settings-updates"));
    let ipc = source
        .split("fn handle_tray_action<")
        .nth(1)
        .unwrap()
        .split("\n}")
        .next()
        .unwrap();
    assert!(!ipc.contains("install_from_tray"));
    assert!(!ipc.contains("install_update"));
}
