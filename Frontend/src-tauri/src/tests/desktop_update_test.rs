use super::*;
use serde_json::json;
use std::cell::Cell;
use std::future::ready;
use std::sync::{Arc, Barrier};

mod minisign_fixture;

fn mock_shell(manager: BackendManager) -> tauri::App<tauri::test::MockRuntime> {
    use tauri::test::{mock_builder, mock_context, noop_assets};
    mock_builder()
        .manage(manager)
        .manage(TrayState::default())
        .manage(FileImportState::default())
        .build(mock_context(noop_assets()))
        .unwrap()
}

#[test]
fn shell_lifecycle_failed_launch_recovers_even_if_the_calling_window_was_destroyed() {
    use std::sync::atomic::AtomicUsize;
    struct Sentinel;
    impl tauri::Resource for Sentinel {}
    for owner in [Owner::Main, Owner::TrayPanel, Owner::NativeTray] {
        let stops = Arc::new(AtomicUsize::new(0));
        let observed = stops.clone();
        let manager = BackendManager::with_terminator(
            None,
            Arc::new(move |_| {
                observed.fetch_add(1, Ordering::SeqCst);
            }),
        );
        let app = mock_shell(manager.clone());
        let supervisor = app.handle().clone();
        let resource = supervisor.resources_table().add(Sentinel);
        let files = app.state::<FileImportState>();
        let (mut admission, _) = begin(&supervisor, owner).unwrap().unwrap();
        let session = lock_unpoisoned(&manager.state).session();
        admission.reserve().unwrap();
        release_window(&supervisor, MAIN_WINDOW_LABEL);
        release_window(&supervisor, TRAY_PANEL_LABEL);
        assert!(tray_status_for_app(&supervisor).update_installing);
        assert!(begin(&supervisor, Owner::Main).unwrap().is_none());
        assert!(files.idle_generation().is_none());
        assert_eq!(stops.load(Ordering::SeqCst), 0);
        // The backend must already be stopped before plugin verification and
        // extraction. Model an acknowledged conditional stop and failed launch.
        admission
            .stop_after_standby(session, "checked", |_, _, _| Ok(()))
            .unwrap();
        assert_eq!(stops.load(Ordering::SeqCst), 1);
        assert!(manager.shutdown_reason() == Some(BackendShutdown::Update(admission.id)));
        assert!(supervisor
            .resources_table()
            .get::<Sentinel>(resource)
            .is_ok());
        drop(admission);
        assert!(manager.shutdown_reason().is_none());
        assert!(files.idle_generation().is_some());
        assert!(!tray_status_for_app(&supervisor).update_installing);
        assert!(begin(&supervisor, owner).unwrap().is_some());
    }
}

#[test]
fn shell_lifecycle_window_close_cancels_pending_transfer_without_releasing_a_new_admission() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_shell(manager.clone());
    let (mut first, closed) = begin(app.handle(), Owner::Main).unwrap().unwrap();
    release_window(app.handle(), MAIN_WINDOW_LABEL);
    let (next, _) = begin(app.handle(), Owner::Main).unwrap().unwrap();
    // Closing wins even when a transfer becomes ready on the same tick.
    assert_eq!(
        async_runtime::block_on(while_open(closed, ready(Ok(())))),
        Err(Problem::Changed)
    );
    assert_eq!(first.reserve(), Err(Problem::Changed));
    drop(first);
    assert!(tray_status_for_app(app.handle()).update_installing);
    assert!(manager.shutdown_reason().is_none());
    drop(next);
    assert!(!tray_status_for_app(app.handle()).update_installing);
}

#[test]
fn shell_lifecycle_failed_handoff_cannot_reopen_a_later_handoff_or_quit() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_shell(manager.clone());
    let (mut first, _) = begin(app.handle(), Owner::Main).unwrap().unwrap();
    let first_id = first.id;
    first.reserve().unwrap();
    let session = lock_unpoisoned(&manager.state).session();
    first
        .stop_after_standby(session, "checked", |_, _, _| Ok(()))
        .unwrap();
    drop(first);
    let (mut second, _) = begin(app.handle(), Owner::NativeTray).unwrap().unwrap();
    second.reserve().unwrap();
    let session = lock_unpoisoned(&manager.state).session();
    second
        .stop_after_standby(session, "checked", |_, _, _| Ok(()))
        .unwrap();
    assert!(!manager.finish_update(Some(first_id)));
    assert!(manager.shutdown_reason() == Some(BackendShutdown::Update(second.id)));
    manager.shutdown(BackendShutdown::Exit);
    drop(second);
    assert!(manager.shutdown_reason() == Some(BackendShutdown::Exit));
}

#[test]
fn file_import_before_during_or_after_verified_download_vetoes_every_install_path() {
    for owner in [Owner::Main, Owner::TrayPanel, Owner::NativeTray] {
        let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
        let app = mock_shell(manager.clone());
        let files = app.state::<FileImportState>();
        files.set_test_active(true);
        assert!(matches!(begin(app.handle(), owner), Err(Problem::Busy)));
        files.set_test_active(false);
        let (mut admission, _) = begin(app.handle(), owner).unwrap().unwrap();
        assert_eq!(admission.check_imports(), Ok(()));
        files.set_test_active(true);
        assert_eq!(admission.check_imports(), Err(Problem::Busy));
        assert_eq!(admission.reserve(), Err(Problem::Changed));
        files.set_test_active(false);
        assert_eq!(admission.check_imports(), Err(Problem::Changed));
        assert_eq!(admission.reserve(), Err(Problem::Changed));
        drop(admission);
        let (mut fresh, _) = begin(app.handle(), owner).unwrap().unwrap();
        assert_eq!(fresh.check_imports(), Ok(()));
        // A selection wins even in the final gap after both idle checks.
        files.set_test_active(true);
        files.set_test_active(false);
        assert_eq!(fresh.reserve(), Err(Problem::Changed));
        drop(fresh);
        assert!(manager.shutdown_reason().is_none());
        assert!(!tray_status_for_app(app.handle()).update_installing);
    }
}

#[test]
fn backend_replacement_while_waiting_for_the_last_confirmation_vetoes_launch() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_shell(manager.clone());
    let (mut admission, _) = begin(app.handle(), Owner::Main).unwrap().unwrap();
    let session = lock_unpoisoned(&manager.state).session();
    assert_eq!(confirm_session(&manager, session), Ok(()));
    lock_unpoisoned(&manager.state).advance_session();
    admission.reserve().unwrap();
    assert_eq!(confirm_session(&manager, session), Err(Problem::Changed));
    // Even an acknowledgement racing with replacement cannot stop it.
    assert_eq!(
        admission.stop_after_standby(session, "checked", |_, _, _| Ok(())),
        Err(Problem::Changed)
    );
    drop(admission);
    assert!(app.state::<FileImportState>().idle_generation().is_some());
    assert!(!tray_status_for_app(app.handle()).update_installing);
    assert!(manager.shutdown_reason().is_none());
}

#[test]
fn all_surfaces_require_the_conditional_stop_after_standby_and_release_on_refusal() {
    for owner in [Owner::Main, Owner::TrayPanel, Owner::NativeTray] {
        let manager =
            BackendManager::with_terminator(None, Arc::new(|_| panic!("unexpected stop")));
        let app = mock_shell(manager.clone());
        let session = lock_unpoisoned(&manager.state).session();
        for problem in [Problem::Changed, Problem::Unconfirmed] {
            let (mut admission, _) = begin(app.handle(), owner).unwrap().unwrap();
            admission.reserve().unwrap();
            assert_eq!(
                admission.stop_after_standby(session, "verified", |_, checked, revision| {
                    assert!(session == checked);
                    assert_eq!(revision, "verified");
                    assert!(app.state::<FileImportState>().idle_generation().is_none());
                    Err(problem)
                }),
                Err(problem)
            );
            drop(admission);
            assert!(app.state::<FileImportState>().idle_generation().is_some());
            assert!(manager.shutdown_reason().is_none());
            assert!(lock_unpoisoned(&manager.state).owns_session(session));
            assert!(!tray_status_for_app(app.handle()).update_installing);
        }
    }
}

#[test]
fn pending_shortcuts_veto_handoff_and_releases_always_reach_their_owner() {
    for owner in [Owner::Main, Owner::TrayPanel, Owner::NativeTray] {
        let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
        let app = mock_shell(manager.clone());
        let handle = app.handle();
        let session = lock_unpoisoned(&manager.state).session();
        let (mut update, _) = begin(handle, owner).unwrap().unwrap();
        let first = begin_shortcut(handle, ShortcutState::Pressed)
            .unwrap()
            .unwrap();
        update.reserve().unwrap();
        // A second accepted press while standby is joining also takes priority.
        let second = begin_shortcut(handle, ShortcutState::Pressed)
            .unwrap()
            .unwrap();
        drop(first);
        assert_eq!(
            update.stop_after_standby(session, "checked", |_, _, _| panic!("pending dispatch")),
            Err(Problem::Busy)
        );
        assert!(manager.shutdown_reason().is_none());
        std::thread::spawn(move || drop(second)).join().unwrap();
        update
            .stop_after_standby(session, "checked", |_, _, _| {
                assert!(matches!(
                    begin_shortcut(handle, ShortcutState::Pressed),
                    Err(Problem::Busy)
                ));
                assert!(matches!(
                    begin_shortcut(handle, ShortcutState::Released),
                    Ok(None)
                ));
                Ok(())
            })
            .unwrap();
        assert!(matches!(
            begin_shortcut(handle, ShortcutState::Pressed),
            Err(Problem::Busy)
        ));
        assert!(matches!(
            begin_shortcut(handle, ShortcutState::Released),
            Ok(None)
        ));
        drop(update);
        assert!(begin_shortcut(handle, ShortcutState::Pressed)
            .unwrap()
            .is_some());
        assert!(manager.shutdown_reason().is_none());
    }
}

#[test]
fn ptt_release_during_a_refused_update_allows_an_immediate_fresh_press() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| panic!("unexpected stop")));
    let app = mock_shell(manager.clone());
    let handle = app.handle();
    let hotkeys = crate::DesktopHotkeyState::new();
    let key = "ctrl+alt+s";
    let id = crate::shortcut_id_for_hotkey(key).unwrap();
    hotkeys.set_registered(
        key.into(),
        String::new(),
        false,
        String::new(),
        "push_to_talk".into(),
        "registered".into(),
    );
    let dispatch = |edge| {
        let _pending = begin_shortcut(handle, edge).ok()?;
        hotkeys.action_for_event(id, edge, Instant::now())
    };
    let press = dispatch(ShortcutState::Pressed)
        .unwrap()
        .push_to_talk
        .unwrap();
    let (mut update, _) = begin(handle, Owner::Main).unwrap().unwrap();
    update.reserve().unwrap();
    let session = lock_unpoisoned(&manager.state).session();
    let mut released_revision = None;
    let result = update.stop_after_standby(session, "checked", |_, _, _| {
        let stop = dispatch(ShortcutState::Released).unwrap();
        assert_eq!(stop.path, "/api/live-mic/stop-request");
        let release = stop.push_to_talk.unwrap();
        assert_eq!(release.gesture_id, press.gesture_id);
        assert!(release.revision > press.revision);
        released_revision = Some(release.revision);
        assert!(dispatch(ShortcutState::Pressed).is_none());
        Err(Problem::Changed)
    });
    assert_eq!(result, Err(Problem::Changed));
    drop(update);
    let next = dispatch(ShortcutState::Pressed)
        .unwrap()
        .push_to_talk
        .unwrap();
    assert_ne!(next.gesture_id, press.gesture_id);
    assert!(next.revision > released_revision.unwrap());
    assert!(manager.shutdown_reason().is_none());
}

#[test]
fn no_launch_if_the_managed_stop_has_not_settled() {
    let (release, stalled) = std::sync::mpsc::channel();
    let stalled = std::sync::Mutex::new(stalled);
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(move |_| {
            let _ = lock_unpoisoned(&stalled).recv_timeout(Duration::from_secs(3));
        }),
    );
    let session = lock_unpoisoned(&manager.state).session();
    let owner = Uuid::new_v4();
    assert!(!manager.shutdown_checked(
        BackendShutdown::Update(owner),
        Duration::from_millis(40),
        Some(session),
    ));
    let wait = lock_unpoisoned(&manager.control.shutdown)
        .as_ref()
        .unwrap()
        .1
        .clone();
    assert!(manager.finish_update(Some(owner)));
    release.send(()).unwrap();
    let (done, _) = wait
        .settled
        .wait_timeout_while(
            lock_unpoisoned(&wait.done),
            Duration::from_secs(3),
            |done| !*done,
        )
        .unwrap();
    assert!(*done && manager.shutdown_reason().is_none());
}

#[test]
fn conditional_shutdown_requires_a_complete_matching_ack_and_never_replays() {
    use std::io::{BufRead, BufReader, Read};
    use std::net::TcpListener;

    let revision = "a".repeat(64);
    let ack = json!({"apiVersion":"1","reserved":true,"revision":revision}).to_string();
    for (status, body, expected) in [
        ("200", ack.as_str(), Ok(())),
        ("200", "", Err(Problem::Unconfirmed)),
        ("404", "{}", Err(Problem::Unconfirmed)),
        ("409", "{}", Err(Problem::Changed)),
        ("200", r#"{"ok":true}"#, Err(Problem::Unconfirmed)),
        (
            "200",
            r#"{"apiVersion":"1","reserved":true,"revision":"changed"}"#,
            Err(Problem::Unconfirmed),
        ),
        ("", "", Err(Problem::Unconfirmed)),
    ] {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let expected_revision = revision.clone();
        let body = body.to_owned();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(3)))
                .unwrap();
            let mut reader = BufReader::new(&stream);
            let mut headers = String::new();
            while !headers.ends_with("\r\n\r\n") {
                assert!(reader.read_line(&mut headers).unwrap() > 0);
            }
            assert!(headers.starts_with("POST /api/runtime/update-reservation HTTP/1.1\r\n"));
            assert!(headers.contains("X-Scriber-Token: fixture\r\n"));
            assert!(headers.contains("Connection: close\r\n"));
            let size: usize = headers
                .lines()
                .find_map(|line| line.strip_prefix("Content-Length: "))
                .unwrap()
                .parse()
                .unwrap();
            let mut data = vec![0; size];
            reader.read_exact(&mut data).unwrap();
            assert_eq!(
                serde_json::from_slice::<Value>(&data).unwrap(),
                json!({
                    "apiVersion":"1", "revision":expected_revision,
                })
            );
            if !status.is_empty() {
                write!(stream, "HTTP/1.1 {status} Reply\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
            }
            drop(stream);
            listener
        });
        assert_eq!(
            post_reservation(port, &revision, |_| Ok("fixture".into())),
            expected
        );
        let listener = server.join().unwrap();
        listener.set_nonblocking(true).unwrap();
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock
        );
    }
}

#[test]
fn closing_the_initiating_document_preserves_the_checked_tray_version_for_retry() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_shell(manager);
    let (admission, _) = begin(app.handle(), Owner::Main).unwrap().unwrap();
    app.state::<TrayState>().update(|state| {
        state.update_available = true;
        state.update_version = Some("2.0.0".into());
        assert!(!state.accepts_update_status(Owner::Main, true));
        assert!(!state.accepts_update_status(Owner::Main, false));
    });
    release_window(app.handle(), MAIN_WINDOW_LABEL);
    drop(admission);
    let status = tray_status_for_app(app.handle());
    assert!(!status.update_installing && status.update_available);
    assert_eq!(status.update_version.as_deref(), Some("2.0.0"));
    assert!(begin(app.handle(), Owner::NativeTray).unwrap().is_some());
}

#[test]
fn webview_confirmation_is_single_use_and_bound_to_the_owner_and_phase() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_shell(manager.clone());
    let (admission, _) = begin(app.handle(), Owner::Main).unwrap().unwrap();
    let handle = app.handle().clone();
    let previous = std::sync::Mutex::new(None);
    let events = Channel::new(move |message| {
        let tauri::ipc::InvokeResponseBody::Json(body) = message else {
            panic!("an update confirmation must never carry package bytes");
        };
        let event: Value = serde_json::from_str(&body).unwrap();
        let challenge = Uuid::parse_str(event["challenge"].as_str().unwrap()).unwrap();
        let tray = handle.state::<TrayState>();
        let mut state = lock_unpoisoned(&tray.inner);
        assert!(!state.confirm(Owner::TrayPanel, challenge, true));
        if let Some(old) = previous.lock().unwrap().replace(challenge) {
            assert!(!state.confirm(Owner::Main, old, true));
        }
        let accept = event["event"] == "download";
        if !accept {
            assert_eq!(event["event"], "install");
            assert_eq!(event["downloadedBytes"], 4);
        }
        assert!(state.confirm(Owner::Main, challenge, accept));
        assert!(!state.confirm(Owner::Main, challenge, true));
        Ok(())
    });
    async_runtime::block_on(async {
        admission
            .confirm(&events, |challenge| InstallEvent::Download {
                challenge,
                version: "2.0.0".into(),
                date: None,
                notes: None,
            })
            .await
            .unwrap();
        let decision = admission
            .confirm(&events, |challenge| InstallEvent::Install {
                challenge,
                downloaded_bytes: 4,
            })
            .await;
        assert_eq!(decision, Err(Problem::Changed));
    });
    drop(admission);
    assert!(manager.shutdown_reason().is_none());
    assert!(!tray_status_for_app(app.handle()).update_installing);
}

#[test]
fn window_close_during_final_confirmation_cannot_leave_a_waiter_or_authorize_install() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_shell(manager.clone());
    let handle = app.handle().clone();
    let (mut admission, _) = begin(&handle, Owner::TrayPanel).unwrap().unwrap();
    let events = Channel::new(move |_| {
        release_window(&handle, TRAY_PANEL_LABEL);
        Ok(())
    });
    let result =
        async_runtime::block_on(
            admission.confirm(&events, |challenge| InstallEvent::Install {
                challenge,
                downloaded_bytes: 4,
            }),
        );
    assert_eq!(result, Err(Problem::Unconfirmed));
    assert_eq!(admission.reserve(), Err(Problem::Changed));
    assert!(manager.shutdown_reason().is_none());
    assert!(!tray_status_for_app(app.handle()).update_installing);
}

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
        let result = async_runtime::block_on(guarded_download(
            || ready(Ok("stable".to_owned())),
            download(update, None),
        ))
        .map(|((update, bytes), _)| {
            assert_eq!(bytes, b"test");
            update.verify(&bytes).unwrap();
            handed_off.set(true);
        });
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
        json!({"apiVersion":"0", "idle":true, "revision":revision}),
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
        let result = async_runtime::block_on(guarded_download(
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
        ));
        assert_eq!(result, expected.map(|()| (42, "stable".to_owned())));
        assert_eq!(checked.get(), reads);
        assert_eq!(downloaded.get(), before.is_ok());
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
