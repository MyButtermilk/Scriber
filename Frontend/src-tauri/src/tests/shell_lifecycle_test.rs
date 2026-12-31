use super::{assert_prompt, gated_terminator, read_http_request_head, spawn_idle_test_child};
use crate::{
    request_backend_shutdown, BackendAccess, BackendManager, DesktopHotkeyState, DEFAULT_HOST,
};
use std::{
    io::{Read, Write},
    net::TcpListener,
    sync::{atomic::Ordering, Arc, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{
    test::{mock_builder, mock_context, noop_assets},
    Listener, Manager,
};

#[test]
fn session_change_wakes_supervisor_even_when_old_refresh_returns_late() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let old = crate::lock_unpoisoned(&manager.state).session();
    assert!(manager.finish_hotkey_refresh(old, true));
    let worker = manager.clone();
    let (ready_tx, ready_rx) = std::sync::mpsc::channel();
    let supervisor = thread::spawn(move || {
        let state = crate::lock_unpoisoned(&worker.state);
        ready_tx.send(()).unwrap();
        let started = Instant::now();
        let (state, wait) = worker
            .control
            .changed
            .wait_timeout_while(state, Duration::from_secs(2), |state| {
                !state.hotkey_refresh_pending
            })
            .unwrap();
        state.hotkey_refresh_pending
            && !wait.timed_out()
            && started.elapsed() < Duration::from_secs(1)
    });
    ready_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    crate::lock_unpoisoned(&manager.state).advance_session();
    assert!(!manager.finish_hotkey_refresh(old, true));
    assert!(
        supervisor.join().unwrap(),
        "idle supervisor missed new session"
    );
}

#[cfg(windows)]
#[test]
fn unsupported_remote_binding_keeps_local_registration_and_settles() {
    let app = mock_builder().build(mock_context(noop_assets())).unwrap();
    let hotkeys = DesktopHotkeyState::new();
    hotkeys.set_registered(
        "Ctrl+Alt+Home".into(),
        String::new(),
        false,
        String::new(),
        "toggle".into(),
        "Local hotkey registered".into(),
    );
    hotkeys.configure_remote(app.handle(), true).unwrap();
    let degraded = hotkeys.status();
    assert!(degraded.registered);
    assert!(degraded.message.contains("Remote Desktop"));
    hotkeys.configure_remote(app.handle(), true).unwrap();
    assert_eq!(hotkeys.status().message, degraded.message);
    hotkeys.configure_remote(app.handle(), false).unwrap();
    assert_eq!(hotkeys.status().message, "Local hotkey registered");
}

fn hold_backend_state(manager: &BackendManager) -> impl FnOnce() {
    let owner = manager.clone();
    let (held_tx, held_rx) = std::sync::mpsc::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let blocker = thread::spawn(move || {
        let _guard = crate::lock_unpoisoned(&owner.state);
        held_tx.send(()).unwrap();
        let _ = release_rx.recv_timeout(Duration::from_secs(1));
    });
    held_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    move || {
        let _ = release_tx.send(());
        blocker.join().unwrap();
    }
}

#[test]
fn exit_deadline_includes_waiting_for_a_busy_state_mutex() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let release = hold_backend_state(&manager);
    assert_prompt("backend state lock", || {
        manager.shutdown_with_timeout(crate::BackendShutdown::Exit, Duration::from_millis(40));
        manager.shutdown(crate::BackendShutdown::Exit);
    });
    release();
    assert!(!manager.ensure_started().ready);
}

#[test]
fn expired_update_worker_cannot_stop_a_resumed_session() {
    let stops = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let seen = stops.clone();
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(move |_| {
            seen.fetch_add(1, Ordering::SeqCst);
        }),
    );
    let release = hold_backend_state(&manager);
    let id = uuid::Uuid::new_v4();
    manager.shutdown_with_timeout(
        crate::BackendShutdown::Update(id),
        Duration::from_millis(40),
    );
    let wait = crate::lock_unpoisoned(&manager.control.shutdown)
        .as_ref()
        .unwrap()
        .1
        .clone();
    assert!(manager.finish_update(Some(id)));
    release();
    let (done, _) = wait
        .settled
        .wait_timeout_while(
            crate::lock_unpoisoned(&wait.done),
            Duration::from_secs(3),
            |done| !*done,
        )
        .unwrap();
    assert!(*done);
    assert_eq!(stops.load(Ordering::SeqCst), 0);
    assert!(manager.shutdown_reason().is_none());
}

#[test]
fn unexpected_exit_detaches_before_slow_audio_cleanup_and_joins_quit() {
    let gate = gated_terminator();
    let manager = BackendManager::with_terminator(None, gate.terminator.clone());
    manager.configure_launch("0.0.0-test".into(), None).unwrap();
    let mut exited = spawn_idle_test_child();
    exited.kill().unwrap();
    exited.wait().unwrap();
    {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.child = Some(exited);
        state.last_ready_at = Some(Instant::now());
        state.hotkey_refresh_pending = false;
    }
    let probing = manager.clone();
    let probe = thread::spawn(move || probing.fast_ready_access().is_none());
    gate.entered.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_prompt("detached crash drain", || {
        let state = crate::lock_unpoisoned(&manager.state);
        assert!(state.terminating.is_some());
        assert!(state.last_ready_at.is_none());
        assert!(state.hotkey_refresh_pending);
    });
    // Admit Quit now, but force its worker to see the state *after* crash
    // cleanup has removed the terminating marker. No scheduler timing needed.
    let (resume, paused) = std::sync::mpsc::channel();
    assert_prompt("quit during crash drain", || {
        assert!(!manager.shutdown_checked_with_worker_start(
            crate::BackendShutdown::Exit,
            Duration::from_millis(40),
            None,
            move || paused.recv_timeout(Duration::from_secs(5)).unwrap(),
        ));
    });
    let wait = crate::lock_unpoisoned(&manager.control.shutdown)
        .as_ref()
        .unwrap()
        .1
        .clone();
    gate.release.send(()).unwrap();
    drop(gate.release); // A duplicate invocation should fail the count, not hang.
    assert!(probe.join().unwrap());
    resume.send(()).unwrap();
    let (done, _) = wait
        .settled
        .wait_timeout_while(
            crate::lock_unpoisoned(&wait.done),
            Duration::from_secs(3),
            |done| !*done,
        )
        .unwrap();
    assert!(*done, "shutdown worker did not settle");
    drop(done);
    assert_eq!(gate.calls.load(Ordering::SeqCst), 1);
    assert!(!manager.ensure_started().ready);
}

#[test]
fn completed_update_drain_cannot_satisfy_an_independent_later_quit() {
    let (observed, stops) = std::sync::mpsc::channel();
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(move |termination| observed.send(termination.shutdown).unwrap()),
    );
    let owner = uuid::Uuid::new_v4();
    let update = crate::BackendShutdown::Update(owner);
    let exit = crate::BackendShutdown::Exit;
    assert!(manager.shutdown_checked(update, Duration::from_secs(3), None));
    assert!(manager.finish_update(Some(owner)));
    assert!(manager.shutdown_checked(exit, Duration::from_secs(3), None));
    assert!(stops.try_recv().unwrap() == Some(update));
    assert!(stops.try_recv().unwrap() == Some(exit));
    assert!(stops.try_recv().is_err());
}

#[cfg(windows)]
#[test]
fn live_unrelated_listener_does_not_receive_a_managed_shutdown_token() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(|termination| crate::terminate_managed_child_with_audio(termination, |_| 0)),
    );
    {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.port = port;
        state.base_url = crate::base_url(port);
        state.session_token = "unrelated-test-session".into();
        let child = spawn_idle_test_child();
        state.launch_kind = "python-module".into();
        state.job = crate::attach_child_to_kill_job(&child).0;
        state.child = Some(child);
    }
    manager.shutdown(crate::BackendShutdown::Exit);
    let mut stream = accept_shell_test_request(&listener);
    match stream.read(&mut [0]) {
        Ok(bytes) => assert_eq!(bytes, 0, "disclosed a request to an unrelated listener"),
        Err(error) => assert_eq!(error.kind(), std::io::ErrorKind::ConnectionReset),
    }
}

#[test]
fn fully_written_shutdown_is_allowed_to_drain_without_a_reply() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let server = thread::spawn(move || {
        let mut stream = accept_shell_test_request(&listener);
        let head = read_http_request_head(&mut stream).unwrap();
        assert!(head.starts_with("POST /api/runtime/shutdown HTTP/1.1"));
    });
    let access = BackendAccess {
        base_url: crate::base_url(port),
        session_token: "test-session".into(),
        benchmark_activation_enabled: false,
    };
    let result = request_backend_shutdown(&access, || true, |_| true);
    server.join().unwrap();
    assert_eq!(result.unwrap(), crate::ShutdownAck::Unconfirmed);
}

#[test]
fn rejected_shutdown_does_not_echo_response_or_credentials() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let server = thread::spawn(move || {
        let mut stream = accept_shell_test_request(&listener);
        let _ = read_http_request_head(&mut stream).unwrap();
        stream
            .write_all(b"HTTP/1.1 403 private-test-detail\r\nContent-Length: 7\r\n\r\nprivate")
            .unwrap();
    });
    let access = BackendAccess {
        base_url: crate::base_url(port),
        session_token: "private-test-token".into(),
        benchmark_activation_enabled: false,
    };
    let result = request_backend_shutdown(&access, || true, |_| true);
    server.join().unwrap();
    assert_eq!(result.unwrap_err(), "backend shutdown returned HTTP 403");
}

#[test]
fn invalid_shutdown_credentials_do_not_open_a_socket() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    listener.set_nonblocking(true).unwrap();
    for token in ["", "  ", "test\r\nX-Test: injection"] {
        let access = BackendAccess {
            base_url: crate::base_url(listener.local_addr().unwrap().port()),
            session_token: token.into(),
            benchmark_activation_enabled: false,
        };
        assert_eq!(
            request_backend_shutdown(&access, || true, |_| true).unwrap_err(),
            "invalid managed shutdown credentials"
        );
    }
    assert!(
        matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock)
    );
}

#[test]
fn detaching_backend_invalidates_fast_ready_access() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    manager
        .configure_launch("0.0.0-test".to_string(), None)
        .unwrap();
    let mut state = crate::lock_unpoisoned(&manager.state);
    state.last_ready_at = Some(Instant::now());
    let state = manager.stop_managed_child_outside_lock(state, "Managed backend is stopping");
    assert!(state.last_ready_at.is_none());
}

#[cfg(windows)]
#[test]
fn restart_successor_waits_for_mutex_and_restores_normal_single_instance_behavior() {
    let name = format!("Local\\ScriberRestartTest-{}", uuid::Uuid::new_v4());
    let first = crate::acquire_single_instance_guard(&name).unwrap();
    first.announce_restart();
    let successor_name = name.clone();
    let (enter_tx, enter_rx) = std::sync::mpsc::channel();
    let (primary_tx, primary_rx) = std::sync::mpsc::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let successor = thread::spawn(move || {
        enter_tx.send(()).unwrap();
        let primary = crate::acquire_single_instance_guard(&successor_name).unwrap();
        primary_tx.send(()).unwrap();
        let _ = release_rx.recv_timeout(Duration::from_secs(3));
        drop(primary);
    });
    enter_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(matches!(
        primary_rx.recv_timeout(Duration::from_millis(80)),
        Err(std::sync::mpsc::RecvTimeoutError::Timeout)
    ));
    drop(first);
    primary_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_prompt("ordinary duplicate after restart", || {
        assert!(crate::acquire_single_instance_guard(&name).is_err());
    });
    release_tx.send(()).unwrap();
    successor.join().unwrap();
    assert!(crate::acquire_single_instance_guard(&name).is_ok());
}

#[test]
fn failed_hotkey_resume_retries_after_supervisor_success() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let hotkeys = DesktopHotkeyState::new();
    hotkeys.set_capture_suspended(true, "recording".to_string());
    let (_, generation) = hotkeys.retire_capture_renderer();
    let generation = generation.unwrap();
    let app = mock_builder()
        .manage(manager.clone())
        .manage(hotkeys)
        .build(mock_context(noop_assets()))
        .unwrap();
    let session = crate::lock_unpoisoned(&manager.state).session();
    assert!(manager.finish_hotkey_refresh(session, true));
    assert!(!manager.hotkey_refresh_pending());
    let resumed = crate::set_global_hotkey_capture_active_blocking(app.handle(), false, generation);
    assert!(resumed.is_err(), "backend is not ready during resume");
    assert!(manager.hotkey_refresh_pending());
    assert_prompt("idle retry wake", || {
        manager.wait_for_supervisor_tick(crate::BACKEND_SUPERVISOR_IDLE_INTERVAL)
    });
    assert!(crate::refresh_pending_hotkey(app.handle(), false).is_ok());
    assert!(crate::refresh_pending_hotkey(app.handle(), true).is_err());
    assert!(manager.finish_hotkey_refresh(session, true));
    assert!(crate::refresh_pending_hotkey(app.handle(), true).is_ok());
}

#[test]
fn quit_joins_an_inflight_stop_and_seals_every_start_path() {
    let gate = gated_terminator();
    let manager = BackendManager::with_terminator(None, gate.terminator.clone());
    manager.configure_launch("0.0.0-test".into(), None).unwrap();
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    listener.set_nonblocking(true).unwrap();
    {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.port = listener.local_addr().unwrap().port();
        state.base_url = crate::base_url(state.port);
        state.child = Some(spawn_idle_test_child());
    }
    let restarting = manager.clone();
    let stop = thread::spawn(move || restarting.restart());
    gate.entered.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(
        matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock),
        "a managed restart must not probe for an external backend"
    );
    let exiting = manager.clone();
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let exit = thread::spawn(move || {
        exiting.shutdown(crate::BackendShutdown::Exit);
        done_tx.send(()).unwrap();
    });
    let state = crate::lock_unpoisoned(&manager.state);
    let (state, _) = manager
        .control
        .changed
        .wait_timeout_while(state, Duration::from_secs(3), |_| {
            manager.shutdown_reason().is_none()
        })
        .unwrap();
    assert!(manager.shutdown_reason().is_some());
    drop(state);
    assert!(
        done_rx.try_recv().is_err(),
        "must wait for the detached process"
    );
    assert!(manager.fast_ready_access().is_none());
    assert!(manager.restart().is_err());
    assert!(!manager.ensure_started().ready);
    gate.release.send(()).unwrap();
    assert!(stop.join().unwrap().is_err());
    done_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    exit.join().unwrap();
    assert!(!manager.ensure_started().running);
    assert!(manager.restart().is_err());
    manager.shutdown(crate::BackendShutdown::Exit);
    assert!(!manager.wait_for_supervisor_tick(crate::BACKEND_SUPERVISOR_IDLE_INTERVAL));
    drop(manager);
    assert_eq!(gate.calls.load(Ordering::SeqCst), 1);
}

#[test]
fn stalled_cleanup_has_one_deadline_for_all_exit_events() {
    let gate = gated_terminator();
    let manager = BackendManager::with_terminator(None, gate.terminator.clone());
    assert_prompt("stalled cleanup", || {
        manager.shutdown_with_timeout(crate::BackendShutdown::Exit, Duration::from_millis(40));
    });
    gate.entered.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_prompt("second exit event", || {
        manager.shutdown(crate::BackendShutdown::Exit)
    });
    assert_eq!(gate.calls.load(Ordering::SeqCst), 1);
    gate.release.send(()).unwrap();
    let state = crate::lock_unpoisoned(&manager.state);
    let (state, _) = manager
        .control
        .changed
        .wait_timeout_while(state, Duration::from_secs(3), |s| s.terminating.is_some())
        .unwrap();
    assert!(state.terminating.is_none());
    assert!(manager.shutdown_reason().is_some());
}

#[test]
fn old_backend_cannot_settle_new_hotkey_registration() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let old = crate::lock_unpoisoned(&manager.state).session();
    assert!(manager.finish_hotkey_refresh(old, true));
    let state = crate::lock_unpoisoned(&manager.state);
    let state = manager.stop_managed_child_outside_lock(state, "restarting");
    let current = state.session();
    drop(state);
    assert!(!manager.finish_hotkey_refresh(old, true));
    assert!(manager.hotkey_refresh_pending());
    assert!(manager.finish_hotkey_refresh(current, true));
    assert!(!manager.finish_hotkey_refresh(old, false));
    assert!(!manager.hotkey_refresh_pending());
    // A replacement after an unexpected exit can reuse both port and PID.
    let mut state = crate::lock_unpoisoned(&manager.state);
    state.advance_session();
    let replacement = state.session();
    drop(state);
    assert_eq!(current.port, replacement.port);
    assert_eq!(current.child_pid, replacement.child_pid);
    assert!(!manager.finish_hotkey_refresh(current, true));
    assert!(manager.hotkey_refresh_pending());
}

#[test]
fn failed_explicit_refresh_wakes_an_idle_supervisor() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let session = crate::lock_unpoisoned(&manager.state).session();
    assert!(manager.finish_hotkey_refresh(session, true));
    let worker = manager.clone();
    let (ready_tx, ready_rx) = std::sync::mpsc::channel();
    let (wake_tx, wake_rx) = std::sync::mpsc::channel();
    let supervisor = thread::spawn(move || {
        ready_tx.send(()).unwrap();
        let running = worker.wait_for_supervisor_tick(crate::BACKEND_SUPERVISOR_IDLE_INTERVAL);
        let _ = wake_tx.send(running);
    });
    ready_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(manager.finish_hotkey_refresh(session, false));
    let wake = wake_rx.recv_timeout(Duration::from_secs(3));
    manager.shutdown(crate::BackendShutdown::Exit);
    supervisor.join().unwrap();
    assert_eq!(wake, Ok(true));
}

#[test]
fn delayed_capture_enable_cannot_outlive_a_hidden_or_destroyed_renderer() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_builder()
        .manage(manager)
        .manage(DesktopHotkeyState::new())
        .build(mock_context(noop_assets()))
        .unwrap();
    let hotkeys = app.state::<DesktopHotkeyState>();
    for hidden in [true, false] {
        let old = crate::HotkeyCaptureOwner {
            renderer: hotkeys.capture_renderer(),
            capture: 9,
        };
        if hidden {
            crate::release_hotkey_capture_of_hidden_window(app.handle(), crate::MAIN_WINDOW_LABEL);
        } else {
            crate::release_hotkey_capture_of_destroyed_window(
                app.handle(),
                crate::MAIN_WINDOW_LABEL,
            );
        }
        assert!(hotkeys.request_capture_transition(old, true).is_none());
        assert!(!crate::lock_unpoisoned(&hotkeys.inner).capture_requested);
    }
}

#[test]
fn a_late_save_cannot_release_another_dialog_and_an_early_release_fences_its_enable() {
    let hotkeys = DesktopHotkeyState::new();
    let dialog = |capture| crate::HotkeyCaptureOwner {
        renderer: hotkeys.capture_renderer(),
        capture,
    };
    assert!(hotkeys
        .request_capture_transition(dialog(1), false)
        .is_none());
    assert!(hotkeys
        .request_capture_transition(dialog(1), true)
        .is_none());
    let older = dialog(2);
    let current = dialog(3);
    assert!(hotkeys.request_capture_transition(older, true).is_some());
    let latest = hotkeys.request_capture_transition(current, true).unwrap();
    assert!(hotkeys.request_capture_transition(older, false).is_none());
    assert!(hotkeys.request_capture_transition(older, true).is_none());
    assert_eq!(
        crate::lock_unpoisoned(&hotkeys.inner).capture_generation,
        latest
    );
    assert!(hotkeys.request_capture_transition(current, false).is_some());
    assert!(hotkeys.request_capture_transition(current, true).is_none());
}

#[test]
fn hidden_capture_cancel_is_idempotent_and_does_not_end_new_capture() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_builder()
        .manage(manager.clone())
        .manage(DesktopHotkeyState::new())
        .build(mock_context(noop_assets()))
        .unwrap();
    let hotkeys = app.state::<DesktopHotkeyState>();
    let (tx, rx) = std::sync::mpsc::channel();
    app.listen_any("scriber-hotkey-capture-cancelled", move |_| {
        tx.send(()).unwrap()
    });
    let old = crate::HotkeyCaptureOwner {
        renderer: hotkeys.capture_renderer(),
        capture: 1,
    };
    let start = hotkeys.request_capture_transition(old, true).unwrap();
    crate::release_hotkey_capture_of_hidden_window(app.handle(), "tray-panel");
    assert!(rx.try_recv().is_err());
    let guard = crate::lock_unpoisoned(&hotkeys.registration);
    crate::release_hotkey_capture_of_hidden_window(app.handle(), crate::MAIN_WINDOW_LABEL);
    rx.recv_timeout(Duration::from_secs(2)).unwrap();
    let release = crate::lock_unpoisoned(&hotkeys.inner).capture_generation;
    assert_ne!(release, start);
    let renewed = crate::HotkeyCaptureOwner {
        renderer: hotkeys.capture_renderer(),
        capture: 1,
    };
    hotkeys.request_capture_transition(renewed, true).unwrap();
    assert!(hotkeys.request_capture_transition(old, false).is_none());
    hotkeys.set_capture_suspended(true, "new capture".into());
    drop(guard);
    let status =
        crate::set_global_hotkey_capture_active_blocking(app.handle(), false, release).unwrap();
    assert!(status.capture_suspended);
    let resume = hotkeys.request_capture_transition(renewed, false).unwrap();
    let result = crate::set_global_hotkey_capture_active_blocking(app.handle(), false, resume);
    assert!(result.is_err(), "backend not yet ready");
    assert!(!hotkeys.is_capture_suspended());
    assert!(hotkeys.request_capture_transition(renewed, false).is_none());
    assert!(manager.hotkey_refresh_pending());
}

#[test]
fn does_not_signal_external_or_already_exited_process_ports() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    listener.set_nonblocking(true).unwrap();
    let port = listener.local_addr().unwrap().port();
    let mut exited = spawn_idle_test_child();
    exited.kill().unwrap();
    exited.wait().unwrap();
    for child in [None, Some(exited)] {
        let termination = crate::ManagedBackendTermination {
            unexpected: None,
            python_redirector: false,
            shutdown: Some(crate::BackendShutdown::Exit),
            child,
            job: None,
            access: BackendAccess {
                base_url: crate::base_url(port),
                session_token: "unused-test-session".into(),
                benchmark_activation_enabled: false,
            },
        };
        crate::terminate_managed_child_with_audio(termination, |_| 0);
        assert!(
            matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock),
            "a stale or external backend must not receive the shutdown request or token"
        );
    }
}

#[test]
fn shutdown_sends_no_credentials_if_the_child_exits_during_connect() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let access = BackendAccess {
        base_url: crate::base_url(port),
        session_token: "unused-test-session".into(),
        benchmark_activation_enabled: false,
    };
    let mut probes = 0;
    let result = request_backend_shutdown(
        &access,
        || {
            probes += 1;
            probes == 1
        },
        |_| true,
    );
    assert!(result.is_err());
    assert_eq!(probes, 2);
    let mut stream = accept_shell_test_request(&listener);
    match stream.read(&mut [0]) {
        Ok(bytes) => assert_eq!(bytes, 0),
        Err(error) => assert_eq!(error.kind(), std::io::ErrorKind::ConnectionReset),
    }
}

#[cfg(windows)]
fn endpoint_fixture_command(mode: &str) -> std::process::Command {
    let mut command = std::process::Command::new(std::env::current_exe().unwrap());
    command
        .args([
            "--exact",
            "tests::shell_lifecycle::shutdown_endpoint_fixture",
            "--ignored",
            "--nocapture",
        ])
        .env("SCRIBER_TEST_SHUTDOWN_REPLY", mode)
        .stdin(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    crate::hide_child_console_window(&mut command);
    command
}

#[cfg(windows)]
#[test]
#[ignore = "isolated process fixture for the shutdown ownership test"]
fn shutdown_endpoint_fixture() {
    let Ok(reply) = std::env::var("SCRIBER_TEST_SHUTDOWN_REPLY") else {
        return;
    };
    if reply == "redirector" {
        // Model the Windows venv launcher. Its interpreter inherits the
        // private job and owns the listener while the launcher waits.
        std::io::stdin().read_exact(&mut [0]).unwrap();
        assert!(endpoint_fixture_command("ack").status().unwrap().success());
        return;
    }
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    // The test runner reads this private pipe. No host paths, tokens or
    // process identifiers are written to the shell log.
    println!(
        "SHUTDOWN_FIXTURE_READY={}",
        listener.local_addr().unwrap().port()
    );
    std::io::stdout().flush().unwrap();
    let mut stream = accept_shell_test_request(&listener);
    let head = read_http_request_head(&mut stream).unwrap();
    assert!(head.contains("X-Scriber-Token: test-quit-session\r\n"));
    if reply == "update" {
        assert!(head.starts_with("POST /api/runtime/update-reservation HTTP/1.1"));
        let length: usize = head
            .lines()
            .find_map(|line| line.strip_prefix("Content-Length: "))
            .unwrap()
            .parse()
            .unwrap();
        assert!(length <= 256);
        let mut bytes = head.split_once("\r\n\r\n").unwrap().1.as_bytes().to_vec();
        let read = bytes.len();
        bytes.resize(length, 0);
        stream.read_exact(&mut bytes[read..]).unwrap();
        let mut body: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(
            body,
            serde_json::json!({"apiVersion":"1","revision":"a".repeat(64)})
        );
        body["reserved"] = true.into();
        let body = body.to_string();
        write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        )
        .unwrap();
    } else {
        assert!(head.starts_with("POST /api/runtime/shutdown HTTP/1.1"));
    }
    if reply == "ack" {
        stream
            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
            .unwrap();
    }
    drop(stream);
    // A caller that kills immediately on EOF loses this finalization.
    thread::sleep(Duration::from_millis(150));
    assert!(
        matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock)
    );
    println!("SHUTDOWN_FIXTURE_DRAINED");
}

#[cfg(windows)]
#[test]
fn quit_drains_audio_around_authenticated_managed_shutdown_once() {
    for mode in ["ack", "lost"] {
        check_managed_shutdown(mode);
    }
}

#[cfg(windows)]
#[test]
fn python_redirector_allows_its_own_job_to_serve_the_shutdown_request() {
    check_managed_shutdown("redirector");
}

#[cfg(windows)]
#[test]
fn conditional_update_verifies_the_process_and_waits_for_drain_without_a_second_post() {
    check_managed_shutdown("update");
}

#[cfg(windows)]
fn check_managed_shutdown(mode: &str) {
    use std::io::{BufRead, BufReader};
    use std::process::Stdio;
    let mut child = endpoint_fixture_command(mode)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let job = if mode == "redirector" {
        let job = crate::attach_child_to_kill_job(&child)
            .0
            .expect("private backend fixture job");
        child.stdin.take().unwrap().write_all(&[1]).unwrap();
        Some(job)
    } else {
        None
    };
    let mut reader = BufReader::new(child.stdout.take().unwrap());
    let port = (&mut reader)
        .lines()
        .map_while(Result::ok)
        .find_map(|line| {
            line.split_once("SHUTDOWN_FIXTURE_READY=")?
                .1
                .trim()
                .parse::<u16>()
                .ok()
        })
        .expect("shutdown test child did not open a loopback socket");
    let output = Mutex::new(reader);
    let order = Arc::new(Mutex::new(Vec::new()));
    let drains = order.clone();
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(move |termination| {
            crate::terminate_managed_child_with_audio(termination, |reason| {
                if reason == "managedBackendReplacementFinal" {
                    let mut report = String::new();
                    output.lock().unwrap().read_to_string(&mut report).unwrap();
                    if report.contains("SHUTDOWN_FIXTURE_DRAINED") {
                        drains.lock().unwrap().push("shutdown".to_owned());
                    }
                }
                drains.lock().unwrap().push(reason.to_owned());
                0
            });
        }),
    );
    {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.port = port;
        state.base_url = crate::base_url(port);
        state.session_token = "test-quit-session".into();
        state.launch_kind = if job.is_some() {
            "python-module"
        } else {
            "sidecar"
        }
        .into();
        state.job = job;
        state.child = Some(child);
    }
    if mode == "update" {
        let session = crate::lock_unpoisoned(&manager.state).session();
        let owner = uuid::Uuid::new_v4();
        crate::desktop_update::reserve_backend(&manager, session, &"a".repeat(64)).unwrap();
        assert!(manager.shutdown_checked(
            crate::BackendShutdown::Update(owner),
            Duration::from_secs(12),
            Some(session),
        ));
        assert_eq!(
            *order.lock().unwrap(),
            [
                "desktopUpdateInstall",
                "shutdown",
                "managedBackendReplacementFinal"
            ]
        );
        assert!(manager.finish_update(Some(owner)));
        return;
    }
    let app = mock_builder()
        .manage(manager.clone())
        .manage(DesktopHotkeyState::new())
        .build(mock_context(noop_assets()))
        .unwrap();
    crate::shutdown_shell(app.handle());
    crate::shutdown_shell(app.handle());
    assert_eq!(
        *order.lock().unwrap(),
        ["shellExit", "shutdown", "managedBackendReplacementFinal"]
    );
    assert!(!manager.ensure_started().running);
}

fn accept_shell_test_request(listener: &TcpListener) -> std::net::TcpStream {
    listener.set_nonblocking(true).unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        match listener.accept() {
            Ok((stream, _)) => {
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(3)))
                    .unwrap();
                return stream;
            }
            Err(error)
                if error.kind() == std::io::ErrorKind::WouldBlock && Instant::now() < deadline =>
            {
                thread::sleep(Duration::from_millis(2));
            }
            Err(error) => panic!("missing loopback request: {error}"),
        }
    }
}

#[test]
fn settings_failure_is_retried_until_authenticated_settings_succeed() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(|termination| {
            if let Some(mut child) = termination.child {
                let _ = child.kill();
                let _ = child.wait();
            }
        }),
    );
    manager.configure_launch("0.0.0-test".into(), None).unwrap();
    let session = {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.port = port;
        state.base_url = crate::base_url(port);
        state.session_token = "test-hotkey-session".into();
        state.child = Some(spawn_idle_test_child());
        state.session()
    };
    let hotkeys = DesktopHotkeyState::new();
    let config = crate::backend_hotkey_config_from_value(&serde_json::json!({}));
    hotkeys.set_registered(
        config.hotkey,
        config.post_processing_hotkey,
        true,
        config.meeting_hotkey,
        config.mode,
        "already registered".into(),
    );
    let app = mock_builder()
        .manage(manager.clone())
        .manage(hotkeys)
        .build(mock_context(noop_assets()))
        .unwrap();
    assert!(manager.finish_hotkey_refresh(session, true));
    let server = thread::spawn(move || {
        for reply in ["401 Unauthorized", "200 OK"] {
            for path in ["/api/health", "/api/settings"] {
                let mut stream = accept_shell_test_request(&listener);
                let head = read_http_request_head(&mut stream).unwrap();
                assert!(head.starts_with(&format!("GET {path} HTTP/1.1")));
                let (status, body) = if path == "/api/health" {
                    (
                        "200 OK",
                        r#"{"ok":true,"apiVersion":"1","runtimeMode":"test"}"#,
                    )
                } else {
                    assert!(head.contains("X-Scriber-Token: test-hotkey-session"));
                    (reply, "{}")
                };
                write!(
                    stream,
                    "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            }
        }
    });
    let failed = crate::refresh_global_hotkey_for_app(app.handle()).unwrap_err();
    assert!(failed.contains("401"));
    assert!(manager.hotkey_refresh_pending());
    crate::refresh_pending_hotkey(app.handle(), true).unwrap();
    assert!(!manager.hotkey_refresh_pending());
    server.join().unwrap();
    // No listener remains: a redundant fetch now would fail.
    crate::refresh_pending_hotkey(app.handle(), true).unwrap();
    manager.shutdown(crate::BackendShutdown::Exit);
}

#[test]
fn shutdown_accepts_a_framed_reply_without_waiting_for_eof() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let (release, wait) = std::sync::mpsc::channel();
    let server = thread::spawn(move || {
        let mut stream = accept_shell_test_request(&listener);
        let _ = read_http_request_head(&mut stream).unwrap();
        stream
            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
            .unwrap();
        let _ = wait.recv_timeout(Duration::from_secs(3));
    });
    let access = BackendAccess {
        base_url: crate::base_url(port),
        session_token: "test-shutdown-session".into(),
        benchmark_activation_enabled: false,
    };
    let reply = request_backend_shutdown(&access, || true, |_| true);
    release.send(()).unwrap();
    server.join().unwrap();
    assert_eq!(reply.unwrap(), crate::ShutdownAck::Confirmed);
}

/// A manager whose detached children are dropped and whose replacement start
/// stays without a launch configuration, so no real backend process appears.
fn manager_without_real_starts() -> BackendManager {
    let slot = Arc::new(std::sync::OnceLock::<BackendManager>::new());
    let own = slot.clone();
    let manager = BackendManager::with_terminator(
        None,
        Arc::new(move |termination| {
            if let Some(mut child) = termination.child {
                let _ = child.kill();
                let _ = child.wait();
            }
            crate::lock_unpoisoned(&own.get().unwrap().state).launch_config = None;
        }),
    );
    let _ = slot.set(manager.clone());
    let mut state = crate::lock_unpoisoned(&manager.state);
    state.port = crate::allocate_loopback_port().unwrap();
    state.base_url = crate::base_url(state.port);
    drop(state);
    manager
}

/// Runs one supervisor tick for a child and reports whether it was replaced.
fn tick_starts_a_replacement(
    manager: &BackendManager,
    child: std::process::Child,
    started_at: Option<Instant>,
) -> bool {
    let detached = {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.launch_config = Some(crate::BackendLaunchConfig {
            app_version: "0.0.0-test".into(),
            resource_dir: None,
        });
        state.child = Some(child);
        state.started_at = started_at;
        // Detaching the child is the first new session, a start the second.
        state.session_generation + 1
    };
    assert!(!manager.ensure_started().ready);
    crate::lock_unpoisoned(&manager.state).session_generation > detached
}

fn exited_test_child() -> std::process::Child {
    let mut child = spawn_idle_test_child();
    child.kill().unwrap();
    child.wait().unwrap();
    child
}

#[test]
fn a_backend_that_cannot_start_is_retried_once_at_once_and_then_after_pauses() {
    let manager = manager_without_real_starts();
    let started = Some(Instant::now());
    assert!(tick_starts_a_replacement(
        &manager,
        exited_test_child(),
        started
    ));
    assert!(!tick_starts_a_replacement(
        &manager,
        exited_test_child(),
        started
    ));
    let status = manager.ensure_started();
    assert!(!status.running && !status.starting);
    assert!(status.message.contains("exited"), "{}", status.message);

    // A crash of a backend that had been ready never waits.
    crate::lock_unpoisoned(&manager.state).end_start_pause();
    for _ in 0..3 {
        assert!(tick_starts_a_replacement(
            &manager,
            exited_test_child(),
            None
        ));
    }

    // One hour of a start that fails after 0.7 s: about 5,100 starts before.
    let (mut seconds, mut starts) = (0.0, 0);
    while seconds < 3600.0 {
        starts += 1;
        seconds += 0.7 + crate::backend_start_pause(starts).as_secs_f64();
    }
    assert!((100..=125).contains(&starts), "{starts} starts per hour");
}

#[test]
fn every_explicit_action_ends_the_pause_between_starts() {
    let manager = manager_without_real_starts();
    let pause = || {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.failed_starts = 9;
        state.start_retry_at = Some(Instant::now() + Duration::from_secs(3600));
    };
    let assert_ended = |action: &str| {
        let state = crate::lock_unpoisoned(&manager.state);
        assert_eq!(state.failed_starts, 0, "{action}");
        assert!(state.start_retry_at.is_none(), "{action}");
    };
    pause();
    let _ = manager.ensure_started_now();
    assert_ended("hotkey, tray recording or retry button");

    manager.configure_launch("0.0.0-test".into(), None).unwrap();
    pause();
    let before = crate::lock_unpoisoned(&manager.state).session_generation;
    let _ = manager.restart();
    assert_ended("restart");
    assert_eq!(
        crate::lock_unpoisoned(&manager.state).session_generation,
        before + 2,
        "restart must start a backend itself"
    );

    pause();
    let owner = uuid::Uuid::new_v4();
    manager.shutdown(crate::BackendShutdown::Update(owner));
    assert!(manager.finish_update(Some(owner)));
    assert_ended("update");
}

#[test]
fn a_start_that_ran_out_of_time_gets_twice_the_time() {
    let _env = crate::lock_unpoisoned(&super::START_TIMEOUT_ENV_LOCK);
    let limits = [0, 1, 2, 3, 4, 5, u32::MAX].map(|n| crate::backend_start_limit(n).as_secs());
    assert_eq!(limits, [30, 60, 120, 240, 480, 480, 480]);

    let manager = manager_without_real_starts();
    let started = || Instant::now().checked_sub(Duration::from_secs(45));
    assert!(started().is_some(), "needs 45 s of uptime");
    // The replacement is immediate, there is no pause after a timeout.
    assert!(tick_starts_a_replacement(
        &manager,
        spawn_idle_test_child(),
        started()
    ));
    assert!(!tick_starts_a_replacement(
        &manager,
        spawn_idle_test_child(),
        started()
    ));
    let mut state = crate::lock_unpoisoned(&manager.state);
    assert_eq!(state.timed_out_starts, 1);
    assert_eq!(state.message, "Managed backend is starting");
    let mut child = state.child.take().unwrap();
    child.kill().unwrap();
    child.wait().unwrap();
}

#[test]
fn a_ready_backend_resets_the_start_limit_and_the_pause() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let manager = manager_without_real_starts();
    manager.configure_launch("0.0.0-test".into(), None).unwrap();
    {
        let mut state = crate::lock_unpoisoned(&manager.state);
        state.port = listener.local_addr().unwrap().port();
        state.base_url = crate::base_url(state.port);
        state.child = Some(spawn_idle_test_child());
        state.timed_out_starts = 3;
        state.failed_starts = 3;
        state.start_retry_at = Some(Instant::now() + Duration::from_secs(3600));
    }
    let server = thread::spawn(move || {
        let mut stream = accept_shell_test_request(&listener);
        let _ = read_http_request_head(&mut stream).unwrap();
        let body = r#"{"ok":true,"apiVersion":"1","runtimeMode":"test"}"#;
        write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
        .unwrap();
    });
    assert!(manager.ensure_started().ready);
    server.join().unwrap();
    {
        let state = crate::lock_unpoisoned(&manager.state);
        assert_eq!((state.timed_out_starts, state.failed_starts), (0, 0));
        assert!(state.start_retry_at.is_none());
    }
    manager.shutdown(crate::BackendShutdown::Exit);
}

#[test]
fn an_unavailable_hotkey_is_retried_less_often_until_something_changes() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let session = crate::lock_unpoisoned(&manager.state).session();
    let fail = || {
        assert!(manager.finish_hotkey_refresh(session, false));
        manager.hotkey_retry_interval().as_millis()
    };
    assert_eq!(
        [(); 8].map(|()| fail()),
        [500, 1_000, 2_000, 4_000, 8_000, 16_000, 30_000, 30_000]
    );
    // One hour: 7,200 registrations before, each with three requests.
    let (mut seconds, mut attempts) = (0.0, 0);
    while seconds < 3600.0 {
        attempts += 1;
        seconds += crate::hotkey_retry_interval(attempts).as_secs_f64();
    }
    assert!(attempts <= 126, "{attempts} registrations per hour");

    assert!(manager.finish_hotkey_refresh(session, true));
    assert_eq!(fail(), 500);
    assert_eq!(fail(), 1_000);
    crate::lock_unpoisoned(&manager.state).advance_session();
    assert_eq!(manager.hotkey_retry_interval(), Duration::from_millis(500));
}

#[test]
fn explicit_refresh_and_new_session_end_a_long_hotkey_wait() {
    let manager = BackendManager::with_terminator(None, Arc::new(|_| {}));
    let app = mock_builder()
        .manage(manager.clone())
        .manage(DesktopHotkeyState::new())
        .build(mock_context(noop_assets()))
        .unwrap();
    let explicit: [&dyn Fn(); 2] = [
        &|| assert!(crate::refresh_global_hotkey_for_app(app.handle()).is_err()),
        &|| {
            crate::lock_unpoisoned(&manager.state).advance_session();
        },
    ];
    for action in explicit {
        let session = crate::lock_unpoisoned(&manager.state).session();
        for _ in 0..9 {
            assert!(manager.finish_hotkey_refresh(session, false));
        }
        let interval = manager.hotkey_retry_interval();
        assert_eq!(interval, crate::SUPERVISOR_RETRY_MAX);
        let worker = manager.clone();
        let (wake_tx, wake_rx) = std::sync::mpsc::channel();
        let supervisor = thread::spawn(move || {
            let _ = wake_tx.send(worker.wait_for_supervisor_tick(interval));
        });
        assert!(
            wake_rx.recv_timeout(Duration::from_millis(100)).is_err(),
            "the pause must hold without a change"
        );
        action();
        assert_eq!(wake_rx.recv_timeout(Duration::from_secs(3)), Ok(true));
        supervisor.join().unwrap();
    }
}
