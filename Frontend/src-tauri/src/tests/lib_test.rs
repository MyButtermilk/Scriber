use super::{
    acquire_single_instance_guard, autostart_command_for_exe, autostart_commands_match,
    backend_executable_names, backend_exit_metadata_payload, backend_spawn_failed_message,
    backend_start_timeout, backend_started_log_message, backend_starting_log_message,
    build_backend_http_request, clear_pooled_backend_streams, desktop_autostart_default_enabled,
    desktop_window_icon_image,
    diagnostic_path_hash, diagnostic_process_id_hash, env_duration_ms, env_flag_enabled,
    find_backend_executable, find_backend_executable_in_dirs, health_response_ready,
    is_safe_transcript_id, is_shell_menu_item, managed_backend_start_timed_out,
    normalize_benchmark_uuid, normalize_global_shortcut, normalize_hotkey_mode,
    parse_desktop_autostart_user_choice, parse_loopback_backend_url,
    parse_shell_menu_smoke_actions, parse_youtube_deep_link, provider_replay_run_id_for_child,
    python_runtime_environment, read_backend_http_response, read_backend_response_limited,
    recent_transcript_ids_from_value, request_backend_json_with_body, request_backend_shutdown,
    resolve_session_token, shell_ipc, shell_ipc_env_pairs, shortcut_id_for_hotkey,
    should_attach_benchmark_hotkey_marker, should_hide_window_instead_of_closing,
    should_show_initializing_overlay_for_hotkey, should_show_tray_panel_for_click,
    should_wait_for_hotkey_backend, split_http_response, tray_icon_image, tray_icon_kind,
    tray_icon_size_for_scale_factor, tray_tooltip, wait_for_child_exit,
    youtube_deep_link_request_from_args, youtube_import_navigation_path, BackendAccess,
    BackendCommandSpec, BackendManager, BackendStatus, BackendStatusChangeTracker,
    DesktopHotkeyState, NativeDeviceObserveOnlyLogState, PooledResponseError, ShellMenuSmokeAction,
    TrayIconKind, TrayState, TrayStatus, TrayStatusInner, UiLocale, YoutubeDeepLinkRequest,
    AUTOSTART_DEFAULT_ENV, BACKEND_START_TIMEOUT, BACKEND_START_TIMEOUT_ENV, DEFAULT_HOST,
    HOTKEY_DISPATCH_DEBOUNCE, MENU_ITEM_COPY_TRANSCRIPT_PREFIX, MENU_ITEM_QUIT,
    MENU_ITEM_REFRESH_RECENT, MENU_ITEM_RESTART_BACKEND, MENU_ITEM_SHOW_WINDOW,
    NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS, NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL,
    SESSION_TOKEN_ENV, SHELL_IPC_API_VERSION_ENV, SHELL_IPC_PIPE_ENV, SHELL_IPC_TOKEN_ENV,
    TRAY_RECENT_TRANSCRIPT_LIMIT,
};
#[cfg(windows)]
use super::{
    ico_resource_bits_for_size, native_windows_window_icons, WINDOWS_TASKBAR_ICON_SIZE,
    WINDOWS_TITLEBAR_ICON_SIZE,
};
use std::{
    env, fs,
    io::{Read, Write},
    net::TcpListener,
    path::PathBuf,
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tauri::tray::{MouseButton, MouseButtonState};
use tauri_plugin_global_shortcut::ShortcutState;

#[test]
fn tls_startup_supports_blocking_and_async_clients_on_worker_threads() {
    super::initialize_tls_crypto_provider();
    let provider = rustls::crypto::CryptoProvider::get_default()
        .expect("TLS provider installed before worker startup")
        .clone();
    super::initialize_tls_crypto_provider();
    assert!(std::sync::Arc::ptr_eq(
        &provider,
        rustls::crypto::CryptoProvider::get_default().expect("TLS provider remains installed")
    ));

    thread::spawn(|| {
        let _blocking_client = reqwest::blocking::Client::builder()
            .build()
            .expect("Outlook blocking client initializes without a crypto-provider panic");
        let _async_client = reqwest::Client::builder()
            .build()
            .expect("Updater async client initializes without a crypto-provider panic");
    })
    .join()
    .expect("HTTP client initialization worker must not panic");
}

#[test]
fn backend_launch_waits_for_setup_without_probing_or_spawning() {
    let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind isolated probe port");
    listener
        .set_nonblocking(true)
        .expect("nonblocking listener");
    let port = listener.local_addr().expect("listener address").port();
    let manager = BackendManager::new(None);
    {
        let mut state = super::lock_unpoisoned(&manager.state);
        state.port = port;
        state.base_url = super::base_url(port);
    }

    assert!(!manager.is_configured());
    let status = manager.ensure_started();
    assert!(!status.ready);
    assert!(!status.running);
    assert!(!status.managed);
    assert!(status.message.contains("waiting for desktop setup"));
    assert!(manager.restart().is_err());
    {
        let mut state = super::lock_unpoisoned(&manager.state);
        let status = super::start_managed_backend(&mut state, 1, "must stay deferred");
        assert!(!status.running);
        assert_eq!(state.port, port);
        assert_eq!(state.base_url, super::base_url(port));
        assert!(state.child.is_none());
        assert!(state.job.is_none());
        assert!(state.started_at.is_none());
        assert!(state.unhealthy_since.is_none());
    }
    assert!(matches!(
        listener.accept(),
        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock
    ));
}

#[test]
fn backend_launch_configuration_binds_package_version_and_resources_once() {
    let manager = BackendManager::new(None);
    let resource_dir = PathBuf::from("installed-resources");
    manager
        .configure_launch("9.8.7".to_string(), Some(resource_dir.clone()))
        .expect("configure from Tauri package information");
    assert!(manager.is_configured());
    assert!(manager.configure_launch("0.1.0".to_string(), None).is_err());
    let state = super::lock_unpoisoned(&manager.state);
    let config = state
        .launch_config
        .as_ref()
        .expect("complete launch inputs");
    assert_eq!(config.app_version, "9.8.7");
    assert_eq!(config.resource_dir.as_ref(), Some(&resource_dir));
    assert!(state.child.is_none());
}

#[test]
fn early_start_thread_and_tauri_state_share_one_backend() {
    let managed = BackendManager::new(None);
    let early = managed.clone();
    managed
        .configure_launch("9.8.7".to_string(), None)
        .expect("configure before the desktop is built");

    // A second handle must never own a second launch or a second process.
    assert!(early.is_configured());
    assert!(early.configure_launch("0.1.0".to_string(), None).is_err());
    assert!(std::ptr::eq(&early.state, &managed.state));
    thread::spawn(move || drop(early))
        .join()
        .expect("early start thread");
    assert!(managed.is_configured());
}

#[test]
fn device_event_monitor_does_not_keep_the_backend_alive() {
    let manager = BackendManager::new(None);
    let access = manager.weak_access();
    assert!(access().is_some());
    drop(manager);
    assert!(access().is_none());
}

#[test]
fn device_event_monitor_starts_before_python_and_the_desktop() {
    let source = include_str!("../lib.rs");
    let position = |needle: &str| source.find(needle).expect(needle);
    let monitor = position("start_native_device_event_monitor(&backend_manager)");
    assert!(position("start_shell_ipc_server(") < monitor);
    assert!(monitor < position("early_manager.ensure_started()"));
    assert!(monitor < position("tauri::Builder::default()"));
}

#[test]
fn tray_action_blocks_on_backend_classifies_blocking_actions() {
    assert!(super::tray_action_blocks_on_backend("restart_backend"));
    assert!(super::tray_action_blocks_on_backend(" toggle_live "));
    assert!(super::tray_action_blocks_on_backend("start_live"));
    assert!(super::tray_action_blocks_on_backend("stop_live"));
    assert!(!super::tray_action_blocks_on_backend("hide"));
}

fn spawn_idle_test_child() -> std::process::Child {
    #[cfg(windows)]
    let mut command = {
        let mut command = std::process::Command::new("ping");
        command.args(["-n", "30", "127.0.0.1"]);
        command
    };
    #[cfg(not(windows))]
    let mut command = {
        let mut command = std::process::Command::new("sleep");
        command.arg("30");
        command
    };
    command
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .expect("spawn idle stand-in for a managed backend")
}

struct GatedTerminator {
    terminator: super::BackendTerminator,
    entered: std::sync::mpsc::Receiver<()>,
    release: std::sync::mpsc::Sender<()>,
    calls: std::sync::Arc<std::sync::atomic::AtomicUsize>,
}

fn gated_terminator() -> GatedTerminator {
    let (entered_tx, entered_rx) = std::sync::mpsc::channel::<()>();
    let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
    let entered_tx = std::sync::Mutex::new(entered_tx);
    let release_rx = std::sync::Mutex::new(release_rx);
    let calls = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let observed_calls = calls.clone();
    let terminator: super::BackendTerminator =
        std::sync::Arc::new(move |termination: super::ManagedBackendTermination| {
            observed_calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let _ = super::lock_unpoisoned(&entered_tx).send(());
            // Disconnection (gate dropped) releases immediately, e.g. for
            // the manager's own Drop at test teardown.
            let _ = super::lock_unpoisoned(&release_rx).recv_timeout(Duration::from_secs(20));
            if let Some(mut child) = termination.child {
                let _ = child.kill();
                let _ = child.wait();
            }
        });
    GatedTerminator {
        terminator,
        entered: entered_rx,
        release: release_tx,
        calls,
    }
}

fn assert_prompt<T>(label: &str, work: impl FnOnce() -> T) -> T {
    let started = Instant::now();
    let value = work();
    let elapsed = started.elapsed();
    assert!(
        elapsed < Duration::from_millis(500),
        "{label} blocked for {elapsed:?} during backend termination"
    );
    value
}

#[test]
fn backend_termination_runs_outside_the_state_lock_without_duplicate_spawn() {
    let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind isolated probe port");
    listener
        .set_nonblocking(true)
        .expect("nonblocking listener");
    let port = listener.local_addr().expect("listener address").port();
    let gate = gated_terminator();
    let manager = std::sync::Arc::new(BackendManager::with_terminator(
        None,
        gate.terminator.clone(),
    ));
    manager
        .configure_launch("0.0.0-test".to_string(), None)
        .expect("configure launch");
    let child = spawn_idle_test_child();
    {
        let mut state = super::lock_unpoisoned(&manager.state);
        state.port = port;
        state.base_url = super::base_url(port);
        state.child = Some(child);
        state.started_at = None;
        state.launch_kind = "test".to_string();
    }

    let terminating_manager = manager.clone();
    let termination = thread::spawn(move || {
        let state = super::lock_unpoisoned(&terminating_manager.state);
        let state = terminating_manager
            .stop_managed_child_outside_lock(state, "Managed backend is restarting");
        (
            state.terminating,
            state.child.is_none(),
            state.started_at.is_none(),
            state.launch_kind.clone(),
        )
    });
    gate.entered
        .recv_timeout(Duration::from_secs(10))
        .expect("termination entered its blocking phase");

    let access = assert_prompt("access()", || manager.access());
    assert_eq!(access.base_url, super::base_url(port));
    let snapshot = assert_prompt("status_from_state", || {
        let state = super::lock_unpoisoned(&manager.state);
        assert!(state.terminating.is_some());
        assert!(state.child.is_none(), "child is detached for termination");
        super::status_from_state(&state, true)
    });
    let concurrent = [
        assert_prompt("ensure_started()", || manager.ensure_started()),
        assert_prompt("restart()", || {
            manager.restart().expect("coalesced restart")
        }),
        snapshot,
    ];
    for status in concurrent {
        assert!(!status.ready, "a terminating backend is never ready");
        assert!(status.running);
        assert!(status.starting, "callers must wait for the replacement");
        assert!(status.managed);
        assert_eq!(status.pid, None);
        assert!(status.message.contains("restarting"));
        assert_eq!(status.launch_kind, "test");
    }
    {
        let state = super::lock_unpoisoned(&manager.state);
        assert!(state.child.is_none(), "no duplicate backend was spawned");
        assert_eq!(state.port, port);
    }
    assert!(
        matches!(
            listener.accept(),
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock
        ),
        "the detached process must not be probed or attached as external"
    );
    assert_eq!(gate.calls.load(std::sync::atomic::Ordering::SeqCst), 1);

    gate.release.send(()).expect("release termination");
    let (terminating, child_cleared, started_cleared, launch_kind) =
        termination.join().expect("termination thread");
    assert_eq!(terminating, None);
    assert!(child_cleared);
    assert!(started_cleared);
    assert_eq!(launch_kind, "none");
    assert_eq!(gate.calls.load(std::sync::atomic::Ordering::SeqCst), 1);
    let after = {
        let state = super::lock_unpoisoned(&manager.state);
        super::status_from_state(&state, false)
    };
    assert!(!after.running && !after.starting && !after.managed);
    drop(gate);
}

#[test]
fn backend_termination_marker_is_cleared_when_the_blocking_phase_panics() {
    let panicked = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let observed = panicked.clone();
    let terminator: super::BackendTerminator =
        std::sync::Arc::new(move |termination: super::ManagedBackendTermination| {
            drop(termination);
            if !observed.swap(true, std::sync::atomic::Ordering::SeqCst) {
                panic!("injected backend termination failure");
            }
        });
    let manager = BackendManager::with_terminator(None, terminator);
    manager
        .configure_launch("0.0.0-test".to_string(), None)
        .expect("configure launch");

    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let state = super::lock_unpoisoned(&manager.state);
        drop(manager.stop_managed_child_outside_lock(state, "Managed backend is restarting"));
    }));
    assert!(result.is_err(), "the injected failure propagates");
    assert!(panicked.load(std::sync::atomic::Ordering::SeqCst));

    let state = super::lock_unpoisoned(&manager.state);
    assert_eq!(state.terminating, None, "termination marker must not stick");
    assert!(state.started_at.is_none());
    assert_eq!(state.launch_kind, "none");
    let status = super::status_from_state(&state, false);
    assert!(!status.starting && !status.managed && !status.running);
}

#[test]
fn stale_termination_generation_cannot_clear_a_newer_termination() {
    // A no-op terminator keeps this test's teardown from running the real
    // global audio drain, which would invalidate parallel audio-start tests.
    let manager = BackendManager::with_terminator(None, std::sync::Arc::new(|_| {}));
    let mut state = super::lock_unpoisoned(&manager.state);
    let (_first, first_generation) =
        super::begin_managed_termination(&mut state, "Managed backend is restarting");
    super::finish_managed_termination(&mut state, first_generation);
    let (_second, second_generation) =
        super::begin_managed_termination(&mut state, "Managed backend is restarting");
    assert_ne!(first_generation, second_generation);
    super::finish_managed_termination(&mut state, first_generation);
    assert_eq!(state.terminating, Some(second_generation));
    super::finish_managed_termination(&mut state, second_generation);
    assert_eq!(state.terminating, None);
}

#[test]
fn health_response_ready_requires_scriber_contract() {
    let response = concat!(
        "HTTP/1.1 200 OK\r\n",
        "Content-Type: application/json\r\n",
        "\r\n",
        r#"{"ok":true,"apiVersion":"1","runtimeMode":"python-web"}"#
    );

    assert!(health_response_ready(response));
}

#[test]
fn youtube_browser_deep_link_accepts_only_the_exact_versioned_contract() {
    let raw = "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&title=Ein%20Titel%20%C3%BCber%20KI&channel=Beispiel";
    let request = parse_youtube_deep_link(raw).expect("valid browser handoff");
    assert_eq!(
        request,
        YoutubeDeepLinkRequest {
            video_id: "0wEjbSYNUM8".to_string(),
            title: Some("Ein Titel über KI".to_string()),
            channel: Some("Beispiel".to_string()),
        }
    );
    assert_eq!(
        youtube_deep_link_request_from_args(["scriber-desktop.exe", "--ignored", raw]),
        Some(request.clone())
    );

    let path = youtube_import_navigation_path(&request, "0123456789abcdef0123456789abcdef");
    let parsed =
        url::Url::parse(&format!("http://tauri.localhost{path}")).expect("navigation path URL");
    let query = parsed
        .query_pairs()
        .map(|(key, value)| (key.into_owned(), value.into_owned()))
        .collect::<std::collections::HashMap<_, _>>();
    assert_eq!(
        query.get("browserVideo").map(String::as_str),
        Some("0wEjbSYNUM8")
    );
    assert_eq!(
        query.get("browserTitle").map(String::as_str),
        Some("Ein Titel über KI")
    );
    assert_eq!(
        query.get("browserChannel").map(String::as_str),
        Some("Beispiel")
    );
    assert_eq!(
        query.get("browserRequest").map(String::as_str),
        Some("0123456789abcdef0123456789abcdef")
    );
}

#[test]
fn youtube_browser_deep_link_rejects_ambiguous_or_untrusted_shapes() {
    for raw in [
        "https://youtube/transcribe?v=1&video=0wEjbSYNUM8",
        "scriber://evil/transcribe?v=1&video=0wEjbSYNUM8",
        "scriber://youtube/other?v=1&video=0wEjbSYNUM8",
        "scriber://youtube/transcribe?video=0wEjbSYNUM8",
        "scriber://youtube/transcribe?v=2&video=0wEjbSYNUM8",
        "scriber://youtube/transcribe?v=1&video=too-short",
        "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&video=abcdefghijk",
        "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&unknown=value",
        "scriber://user@youtube/transcribe?v=1&video=0wEjbSYNUM8",
        "scriber://youtube:42/transcribe?v=1&video=0wEjbSYNUM8",
        "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8#fragment",
        "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&title=%00bad",
    ] {
        assert!(parse_youtube_deep_link(raw).is_none(), "accepted {raw}");
    }
}

fn runtime_policy_fixture(
    root: &std::path::Path,
    flavor: &str,
    tail: bool,
    jit_available: bool,
    jit_expected: bool,
) -> BackendCommandSpec {
    let internal = root.join("_internal");
    fs::create_dir_all(&internal).expect("create internal runtime");
    fs::write(internal.join("python315.dll"), b"dll!").expect("write runtime dll");
    fs::write(
        root.join("python-runtime-manifest.json"),
        serde_json::to_vec(&serde_json::json!({
            "schemaVersion": 1,
            "name": "scriber-python-runtime-policy",
            "python": {
                "version": "3.15.3",
                "cacheTag": "cpython-315",
                "dll": {
                    "path": "_internal/python315.dll",
                    "length": 4,
                    "sha256": "0".repeat(64),
                }
            },
            "runtimeFlavor": flavor,
            "variantId": match (flavor, jit_expected) {
                ("Official", false) => "O0",
                ("Official", true) => "O1",
                ("ClangPgo", false) => "C0",
                ("ClangPgo", true) => "C1",
                ("ClangPgoTail", false) => "T0",
                ("ClangPgoTail", true) => "T1",
                _ => "invalid",
            },
            "compiler": if flavor == "Official" { "MSC v.1952 64 bit (AMD64)" } else { "Clang 21.1.4" },
            "tailCallInterpreter": tail,
            "jit": {
                "available": jit_available,
                "expected": jit_expected,
                "active": jit_expected,
            },
            "runtimeLockSha256": "1".repeat(64),
        }))
        .expect("serialize policy"),
    )
    .expect("write runtime policy");
    BackendCommandSpec {
        program: root.join("scriber-backend.exe"),
        args: Vec::new(),
        working_dir: root.to_path_buf(),
        launch_kind: "sidecar".to_string(),
    }
}

#[test]
fn python_runtime_policy_selects_explicit_disabled_jit() {
    let root = env::temp_dir().join(format!(
        "scriber-python-policy-{}",
        uuid::Uuid::new_v4().simple()
    ));
    let spec = runtime_policy_fixture(&root, "Official", true, true, false);
    let selected = python_runtime_environment(&spec).expect("valid runtime policy");
    let expected_manifest = root.join("python-runtime-manifest.json");

    assert_eq!(selected.jit, "0");
    assert_eq!(
        selected.manifest_path.as_deref(),
        Some(expected_manifest.as_path())
    );
    assert_eq!(selected.runtime_lock_sha256, Some("1".repeat(64)));
    fs::remove_dir_all(root).expect("remove runtime fixture");
}

#[test]
fn python_runtime_policy_rejects_inconsistent_tail_and_jit() {
    let root = env::temp_dir().join(format!(
        "scriber-python-policy-invalid-{}",
        uuid::Uuid::new_v4().simple()
    ));
    let spec = runtime_policy_fixture(&root, "ClangPgo", true, false, true);
    let error = python_runtime_environment(&spec).expect_err("invalid policy must fail");

    assert!(error.contains("runtime flavor") || error.contains("JIT policy"));
    fs::remove_dir_all(root).expect("remove runtime fixture");
}

#[test]
fn backend_log_messages_hash_paths_and_process_ids() {
    let program =
        PathBuf::from(r"C:\Users\private-user\AppData\Local\Scriber\scriber-backend.exe");
    let data_dir = PathBuf::from(r"C:\Users\private-user\AppData\Roaming\Scriber");
    let starting = backend_starting_log_message("sidecar", &program, 8765, &data_dir);
    let started = backend_started_log_message(424_242, "sidecar");
    let spawn_error = backend_spawn_failed_message(
        &program,
        &std::io::Error::new(std::io::ErrorKind::NotFound, "missing"),
    );

    assert!(starting.contains("program_label=scriber-backend.exe"));
    assert!(starting.contains(&format!(
        "program_path_hash={}",
        diagnostic_path_hash(&program)
    )));
    assert!(starting.contains(&format!(
        "data_dir_hash={}",
        diagnostic_path_hash(&data_dir)
    )));
    assert!(!starting.contains("private-user"));
    assert!(!spawn_error.contains("private-user"));
    assert!(started.contains(&format!("pid_hash={}", diagnostic_process_id_hash(424_242))));
    assert!(!started.contains("pid=424242"));
}

#[test]
fn backend_exit_metadata_omits_the_raw_process_id() {
    let payload = backend_exit_metadata_payload(424_242, "sidecar", "exit code: 1");
    let expected_pid_hash = diagnostic_process_id_hash(424_242);

    assert!(payload.get("pid").is_none());
    assert_eq!(
        payload.get("pidHash").and_then(|value| value.as_str()),
        Some(expected_pid_hash.as_str()),
    );
    assert!(!payload.to_string().contains("424242"));
}

#[test]
fn backend_status_command_payload_omits_the_raw_process_id() {
    let status = BackendStatus {
        base_url: "http://127.0.0.1:8765".to_string(),
        running: true,
        ready: true,
        starting: false,
        managed: true,
        pid: Some(424_242),
        message: "ready".to_string(),
        runtime_mode: "tauri-supervised".to_string(),
        launch_kind: "sidecar".to_string(),
    };
    let payload = serde_json::to_value(status).expect("backend status must serialize");

    assert!(payload.get("pid").is_none());
    assert!(!payload.to_string().contains("424242"));
}

fn backend_status_fixture() -> BackendStatus {
    BackendStatus {
        base_url: "http://127.0.0.1:8765".to_string(),
        running: false,
        ready: false,
        starting: false,
        managed: true,
        pid: None,
        message: "Backend not started".to_string(),
        runtime_mode: "tauri-supervised".to_string(),
        launch_kind: "sidecar".to_string(),
    }
}

#[test]
fn backend_status_changes_track_startup_failure_and_recovery() {
    let mut tracker = BackendStatusChangeTracker::default();
    let mut status = backend_status_fixture();
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    status.running = true;
    status.starting = true;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    status.ready = true;
    status.starting = false;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    // A failed health check is meaningful even while the child still runs.
    status.ready = false;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    status.running = false;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    status.running = true;
    status.starting = true;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    status.ready = true;
    status.starting = false;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));
}

#[test]
fn backend_status_changes_ignore_diagnostic_message_and_process_metadata() {
    let mut tracker = BackendStatusChangeTracker::default();
    let mut status = backend_status_fixture();
    status.running = true;
    status.starting = true;
    assert!(tracker.observe(&status));

    for attempt in 1..=5 {
        status.message = format!("Managed backend is starting (health attempt {attempt})");
        status.pid = Some(attempt);
        assert!(!tracker.observe(&status));
    }
}

#[test]
fn backend_status_changes_track_backend_url_without_a_readiness_change() {
    let mut tracker = BackendStatusChangeTracker::default();
    let mut status = backend_status_fixture();
    status.running = true;
    status.ready = true;
    assert!(tracker.observe(&status));

    status.base_url = "http://127.0.0.1:8766".to_string();
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));
}

#[test]
fn backend_status_changes_track_starting_without_a_running_or_ready_change() {
    let mut tracker = BackendStatusChangeTracker::default();
    let mut status = backend_status_fixture();
    status.running = true;
    assert!(tracker.observe(&status));

    status.starting = true;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));

    status.starting = false;
    assert!(tracker.observe(&status));
    assert!(!tracker.observe(&status));
}

#[cfg(windows)]
#[test]
fn child_exit_wait_respects_deadline() {
    let mut child = std::process::Command::new("cmd")
        .args(["/C", "ping -n 30 127.0.0.1 >NUL"])
        .spawn()
        .expect("spawn long-running child");
    let started = Instant::now();

    assert!(!wait_for_child_exit(&mut child, Duration::from_millis(20)));
    assert!(started.elapsed() < Duration::from_millis(500));

    let _ = child.kill();
    let _ = child.wait();
}

#[test]
fn health_response_ready_rejects_generic_ok_payload() {
    let response = concat!(
        "HTTP/1.1 200 OK\r\n",
        "Content-Type: application/json\r\n",
        "\r\n",
        r#"{"ok":true}"#
    );

    assert!(!health_response_ready(response));
}

#[test]
fn health_response_ready_rejects_non_success_status() {
    let response = concat!(
        "HTTP/1.1 503 Service Unavailable\r\n",
        "Content-Type: application/json\r\n",
        "\r\n",
        r#"{"ok":true,"apiVersion":"1","runtimeMode":"python-web"}"#
    );

    assert!(!health_response_ready(response));
}

#[test]
fn external_backend_attachment_requires_the_shell_session_token() {
    assert!(!super::backend_ready_for_snapshot(
        true, false, false, false
    ));
    assert!(super::backend_ready_for_snapshot(true, true, false, false));
    assert!(super::backend_ready_for_snapshot(true, false, true, false));
    assert!(!super::backend_ready_for_snapshot(true, true, false, true));
    assert!(!super::backend_ready_for_snapshot(
        false, true, false, false
    ));
}

#[test]
fn backend_readiness_snapshot_requires_the_same_child_identity_after_relock() {
    assert!(super::backend_snapshot_identity_matches(
        super::DEFAULT_PORT,
        super::DEFAULT_PORT,
        Some(41),
        Some(41),
    ));
    assert!(super::backend_snapshot_identity_matches(
        super::DEFAULT_PORT,
        super::DEFAULT_PORT,
        None,
        None,
    ));
    assert!(!super::backend_snapshot_identity_matches(
        super::DEFAULT_PORT,
        super::DEFAULT_PORT,
        Some(41),
        None,
    ));
    assert!(!super::backend_snapshot_identity_matches(
        super::DEFAULT_PORT,
        super::DEFAULT_PORT,
        None,
        Some(42),
    ));
    assert!(!super::backend_snapshot_identity_matches(
        super::DEFAULT_PORT,
        super::DEFAULT_PORT + 1,
        Some(41),
        Some(41),
    ));
}

#[test]
fn pending_navigation_acknowledgement_cannot_clear_a_newer_request() {
    let state = super::PendingNavigationState::default();
    let first = state.queue("/meetings");
    assert_eq!(state.pending(), Some(first.clone()));

    let second = state.queue("/settings");
    assert!(second.navigation_id > first.navigation_id);
    assert!(!state.acknowledge(first.navigation_id));
    assert_eq!(state.pending(), Some(second.clone()));
    assert!(state.acknowledge(second.navigation_id));
    assert_eq!(state.pending(), None);
}

#[test]
fn authenticated_runtime_identity_requires_scriber_contract_fields() {
    assert!(super::runtime_identity_ready(&serde_json::json!({
        "apiVersion": "1",
        "runtimeMode": "tauri-supervised"
    })));
    assert!(!super::runtime_identity_ready(&serde_json::json!({
        "ok": true
    })));
}

#[test]
fn public_health_cannot_attach_to_a_backend_with_another_session_token() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).expect("bind runtime probe server");
    let port = listener.local_addr().expect("probe server address").port();
    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().expect("accept runtime probe");
        let mut request = [0_u8; 4096];
        let bytes = stream.read(&mut request).expect("read runtime probe");
        let request = String::from_utf8_lossy(&request[..bytes]);
        assert!(request.starts_with("GET /api/runtime HTTP/1.1\r\n"));
        assert!(request.contains("X-Scriber-Token: new-shell-token\r\n"));
        stream
            .write_all(
                b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            )
            .expect("write unauthorized response");
    });
    let access = BackendAccess {
        base_url: format!("http://{DEFAULT_HOST}:{port}"),
        session_token: "new-shell-token".to_string(),
        benchmark_activation_enabled: false,
    };

    assert!(!super::authenticated_backend_ready(&access));
    server.join().expect("runtime probe server joins");
}

#[test]
fn managed_backend_start_timeout_waits_for_grace_period() {
    let now = Instant::now();

    assert!(!managed_backend_start_timed_out(
        None,
        now,
        BACKEND_START_TIMEOUT
    ));
    assert!(!managed_backend_start_timed_out(
        Some(now - (BACKEND_START_TIMEOUT - Duration::from_secs(1))),
        now,
        BACKEND_START_TIMEOUT
    ));
    assert!(managed_backend_start_timed_out(
        Some(now - BACKEND_START_TIMEOUT),
        now,
        BACKEND_START_TIMEOUT
    ));
}

#[test]
fn hotkey_registration_retries_once_after_backend_ready() {
    let manager = BackendManager::with_terminator(None, std::sync::Arc::new(|_| {}));
    let session = super::lock_unpoisoned(&manager.state).session();
    assert!(manager.hotkey_refresh_pending());
    assert!(manager.finish_hotkey_refresh(session, false));
    assert!(manager.hotkey_refresh_pending());
    assert!(manager.finish_hotkey_refresh(session, true));
    assert!(!manager.hotkey_refresh_pending());
}

#[test]
fn missing_backend_hotkeys_use_the_fresh_install_defaults() {
    let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));

    assert_eq!(config.hotkey, super::DEFAULT_LIVE_MIC_HOTKEY);
    assert_eq!(
        config.post_processing_hotkey,
        super::DEFAULT_POST_PROCESSING_HOTKEY
    );
    assert!(config.post_processing_enabled);
    assert_eq!(config.meeting_hotkey, super::DEFAULT_MEETING_HOTKEY);
    assert_eq!(config.mode, "toggle");
}

#[test]
fn post_processing_registration_failure_does_not_block_meetings() {
    let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));
    let mut attempted = Vec::new();
    let outcome = super::register_optional_hotkeys(&config, |hotkey| {
        attempted.push(hotkey.to_string());
        if hotkey == super::DEFAULT_POST_PROCESSING_HOTKEY {
            Err("occupied".to_string())
        } else {
            Ok(())
        }
    });

    assert!(outcome.post_processing_hotkey.is_empty());
    assert_eq!(outcome.meeting_hotkey, super::DEFAULT_MEETING_HOTKEY);
    assert!(!outcome.meeting_fallback);
    assert_eq!(outcome.errors.len(), 1);
    assert_eq!(
        attempted,
        vec![
            super::DEFAULT_POST_PROCESSING_HOTKEY.to_string(),
            super::DEFAULT_MEETING_HOTKEY.to_string()
        ]
    );
}

#[test]
fn occupied_meeting_default_uses_the_documented_fallback() {
    let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));
    let outcome = super::register_optional_hotkeys(&config, |hotkey| {
        if hotkey == super::DEFAULT_MEETING_HOTKEY {
            Err("occupied".to_string())
        } else {
            Ok(())
        }
    });

    assert_eq!(
        outcome.post_processing_hotkey,
        super::DEFAULT_POST_PROCESSING_HOTKEY
    );
    assert_eq!(outcome.meeting_hotkey, super::MEETING_HOTKEY_FALLBACK);
    assert!(outcome.meeting_fallback);
    assert!(outcome.errors.is_empty());
}

#[test]
fn double_meeting_registration_failure_is_not_reported_as_complete() {
    let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));
    let outcome = super::register_optional_hotkeys(&config, |hotkey| {
        if hotkey == super::DEFAULT_POST_PROCESSING_HOTKEY {
            Ok(())
        } else {
            Err("occupied".to_string())
        }
    });

    assert!(outcome.meeting_hotkey.is_empty());
    assert!(!outcome.meeting_fallback);
    assert_eq!(outcome.errors.len(), 1);
    assert!(outcome.errors[0].contains(super::MEETING_HOTKEY_FALLBACK));
}

#[test]
fn meeting_hotkey_reveals_the_meeting_workspace_only() {
    assert_eq!(
        super::workspace_path_for_hotkey_action(super::MEETING_HOTKEY_BACKEND_PATH),
        Some(super::MEETING_WORKSPACE_PATH)
    );
    assert_eq!(
        super::workspace_path_for_hotkey_action("/api/live-mic/toggle"),
        None
    );
}

#[test]
fn window_visibility_accepts_window_with_enough_visible_area() {
    assert!(super::physical_rect_has_min_visible_area(
        1800, 900, 900, 700, 0, 0, 1920, 1080, 96
    ));
    assert!(super::physical_rect_has_min_visible_area(
        0, 0, 900, 700, 0, 0, 1920, 1080, 96
    ));
}

#[test]
fn window_visibility_rejects_offscreen_or_tiny_slivers() {
    assert!(!super::physical_rect_has_min_visible_area(
        2200, 100, 900, 700, 0, 0, 1920, 1080, 96
    ));
    assert!(!super::physical_rect_has_min_visible_area(
        1900, 100, 900, 700, 0, 0, 1920, 1080, 96
    ));
}

static START_TIMEOUT_ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

#[test]
fn backend_start_timeout_can_be_overridden_for_smoke_tests() {
    let _env = super::lock_unpoisoned(&START_TIMEOUT_ENV_LOCK);
    let previous = std::env::var(BACKEND_START_TIMEOUT_ENV).ok();
    std::env::set_var(BACKEND_START_TIMEOUT_ENV, "1250");

    assert_eq!(backend_start_timeout(), Duration::from_millis(1250));
    assert_eq!(super::backend_start_limit(1), Duration::from_millis(2500));

    match previous {
        Some(value) => std::env::set_var(BACKEND_START_TIMEOUT_ENV, value),
        None => std::env::remove_var(BACKEND_START_TIMEOUT_ENV),
    }
}

#[test]
fn managed_backend_unhealthy_timeout_triggers_recovery() {
    let started = Instant::now();
    let timeout = super::backend_unhealthy_timeout();

    assert!(!super::managed_backend_unhealthy_timed_out(
        Some(started),
        started + timeout.saturating_sub(Duration::from_millis(1)),
    ));
    assert!(super::managed_backend_unhealthy_timed_out(
        Some(started),
        started + timeout,
    ));
}

#[test]
fn env_duration_ms_clamps_smoke_values() {
    const TEST_ENV: &str = "SCRIBER_TEST_DURATION_MS";
    let previous = std::env::var(TEST_ENV).ok();

    std::env::set_var(TEST_ENV, "50");
    assert_eq!(
        env_duration_ms(
            TEST_ENV,
            Duration::from_millis(500),
            Duration::from_millis(100),
            Duration::from_millis(1000),
        ),
        Duration::from_millis(100)
    );

    std::env::set_var(TEST_ENV, "1500");
    assert_eq!(
        env_duration_ms(
            TEST_ENV,
            Duration::from_millis(500),
            Duration::from_millis(100),
            Duration::from_millis(1000),
        ),
        Duration::from_millis(1000)
    );

    match previous {
        Some(value) => std::env::set_var(TEST_ENV, value),
        None => std::env::remove_var(TEST_ENV),
    }
}

#[test]
fn shell_menu_smoke_actions_accept_only_safe_smoke_commands() {
    assert_eq!(
        parse_shell_menu_smoke_actions(
            "show-window, unknown; copy-recent hotkey-press hotkey-release overlay-initializing overlay-recording overlay-transcribing overlay-hide quit open",
        ),
        vec![
            ShellMenuSmokeAction::ShowWindow,
            ShellMenuSmokeAction::CopyRecent,
            ShellMenuSmokeAction::HotkeyPress,
            ShellMenuSmokeAction::HotkeyRelease,
            ShellMenuSmokeAction::OverlayInitializing,
            ShellMenuSmokeAction::OverlayRecording,
            ShellMenuSmokeAction::OverlayTranscribing,
            ShellMenuSmokeAction::OverlayHide,
            ShellMenuSmokeAction::Quit,
            ShellMenuSmokeAction::ShowWindow,
        ]
    );
    assert!(parse_shell_menu_smoke_actions("copy-transcript secret").is_empty());
}

#[test]
fn resolve_session_token_prefers_environment_and_can_generate() {
    let previous = std::env::var(SESSION_TOKEN_ENV).ok();

    std::env::set_var(SESSION_TOKEN_ENV, "known-token");
    assert_eq!(resolve_session_token(), "known-token");

    std::env::remove_var(SESSION_TOKEN_ENV);
    assert!(resolve_session_token().len() >= 32);

    match previous {
        Some(value) => std::env::set_var(SESSION_TOKEN_ENV, value),
        None => std::env::remove_var(SESSION_TOKEN_ENV),
    }
}

#[cfg(windows)]
#[test]
fn single_instance_guard_blocks_second_acquisition() {
    let name = format!("Local\\ScriberDesktopTest-{}", unique_test_id());
    let first = acquire_single_instance_guard(&name).unwrap();

    let second = acquire_single_instance_guard(&name);
    assert!(matches!(second, Err(message) if message.contains("already running")));
    let restore_signal = unsafe {
        windows_sys::Win32::System::Threading::WaitForSingleObject(first.show_event, 0)
    };
    assert_eq!(
        restore_signal,
        windows_sys::Win32::Foundation::WAIT_OBJECT_0,
        "a second launch must ask the primary instance to restore its window"
    );

    drop(first);
    let third = acquire_single_instance_guard(&name);
    assert!(third.is_ok());
}

#[cfg(windows)]
#[test]
fn single_instance_guard_hands_a_valid_youtube_link_to_the_primary_instance() {
    use super::{
        acquire_single_instance_guard_with_youtube_request, drain_single_instance_deep_links,
        single_instance_deep_link_queue_dir,
    };

    let name = format!("Local\\ScriberDesktopDeepLinkTest-{}", unique_test_id());
    let queue_dir = single_instance_deep_link_queue_dir(&name);
    let first = acquire_single_instance_guard(&name).expect("primary instance guard");
    let request = YoutubeDeepLinkRequest {
        video_id: "0wEjbSYNUM8".to_string(),
        title: Some("FORBIDDEN_PRIVATE_TITLE".to_string()),
        channel: Some("FORBIDDEN_PRIVATE_CHANNEL".to_string()),
    };

    let second = acquire_single_instance_guard_with_youtube_request(&name, Some(&request));
    let message = match second {
        Err(message) => message,
        Ok(_) => panic!("the secondary instance must exit"),
    };
    assert!(message.contains("queued a validated YouTube browser handoff"));
    assert!(!message.contains("0wEjbSYNUM8"));
    assert!(!message.contains("FORBIDDEN_PRIVATE_TITLE"));
    assert!(!message.contains("FORBIDDEN_PRIVATE_CHANNEL"));

    let drained = drain_single_instance_deep_links(&name, first.started_at_ms);
    assert_eq!(drained, vec![request]);
    let restore_signal = unsafe {
        windows_sys::Win32::System::Threading::WaitForSingleObject(first.show_event, 0)
    };
    assert_eq!(
        restore_signal,
        windows_sys::Win32::Foundation::WAIT_OBJECT_0,
        "the handoff must also restore the hidden primary window"
    );

    drop(first);
    if let Ok(entries) = fs::read_dir(&queue_dir) {
        for entry in entries.flatten() {
            let _ = fs::remove_file(entry.path());
        }
    }
    let _ = fs::remove_dir(&queue_dir);
}

#[test]
fn find_backend_executable_in_dirs_prefers_earlier_directory() {
    let first = unique_test_dir("sidecar-first");
    let second = unique_test_dir("sidecar-second");
    fs::create_dir_all(&first).unwrap();
    fs::create_dir_all(&second).unwrap();
    let first_sidecar = first.join(backend_executable_names()[0]);
    let second_sidecar = second.join(backend_executable_names()[0]);
    fs::write(&first_sidecar, b"first").unwrap();
    fs::write(&second_sidecar, b"second").unwrap();

    let found = find_backend_executable_in_dirs(
        &[first.clone(), second.clone()],
        backend_executable_names(),
    );

    assert_eq!(found, Some(first_sidecar));
    let _ = fs::remove_dir_all(first);
    let _ = fs::remove_dir_all(second);
}

#[test]
fn backend_executable_override_rejects_unapproved_name() {
    let previous = std::env::var("SCRIBER_BACKEND_EXE").ok();
    let dir = unique_test_dir("sidecar-override");
    fs::create_dir_all(&dir).unwrap();
    let executable = dir.join("not-scriber-backend.exe");
    fs::write(&executable, b"test").unwrap();
    std::env::set_var("SCRIBER_BACKEND_EXE", &executable);

    let result = find_backend_executable(None);

    assert!(matches!(
        result,
        Err(message) if message.contains("must point to a Scriber backend sidecar executable")
    ));
    match previous {
        Some(value) => std::env::set_var("SCRIBER_BACKEND_EXE", value),
        None => std::env::remove_var("SCRIBER_BACKEND_EXE"),
    }
    let _ = fs::remove_dir_all(dir);
}

#[test]
fn autostart_command_quotes_executable_path() {
    let exe = PathBuf::from(r"C:\Program Files\Scriber\scriber-desktop.exe");

    assert_eq!(
        autostart_command_for_exe(&exe),
        r#""C:\Program Files\Scriber\scriber-desktop.exe""#
    );
}

#[test]
fn autostart_command_match_accepts_quoted_and_unquoted_path() {
    assert!(autostart_commands_match(
        r#"C:\Program Files\Scriber\scriber-desktop.exe"#,
        r#""C:\Program Files\Scriber\scriber-desktop.exe""#
    ));
}

#[test]
fn autostart_command_match_rejects_legacy_tray_command() {
    assert!(!autostart_commands_match(
        r#""C:\Python313\python.exe" "C:\Scriber\src\tray.py""#,
        r#""C:\Program Files\Scriber\scriber-desktop.exe""#
    ));
}

#[test]
fn desktop_autostart_default_is_enabled_unless_disabled_by_environment() {
    let previous = std::env::var(AUTOSTART_DEFAULT_ENV).ok();

    std::env::remove_var(AUTOSTART_DEFAULT_ENV);
    assert!(desktop_autostart_default_enabled());

    std::env::set_var(AUTOSTART_DEFAULT_ENV, "0");
    assert!(!desktop_autostart_default_enabled());

    std::env::set_var(AUTOSTART_DEFAULT_ENV, "false");
    assert!(!desktop_autostart_default_enabled());

    std::env::set_var(AUTOSTART_DEFAULT_ENV, "1");
    assert!(desktop_autostart_default_enabled());

    match previous {
        Some(value) => std::env::set_var(AUTOSTART_DEFAULT_ENV, value),
        None => std::env::remove_var(AUTOSTART_DEFAULT_ENV),
    }
}

#[test]
fn persisted_autostart_choice_is_strict_and_whitespace_tolerant() {
    assert_eq!(parse_desktop_autostart_user_choice("enabled\n"), Some(true));
    assert_eq!(
        parse_desktop_autostart_user_choice(" disabled \r\n"),
        Some(false)
    );
    assert_eq!(parse_desktop_autostart_user_choice("true"), None);
    assert_eq!(parse_desktop_autostart_user_choice(""), None);
}

#[test]
fn env_flag_enabled_accepts_common_negative_values() {
    for value in ["0", "false", "no", "off", "disabled"] {
        assert!(!env_flag_enabled(value));
    }
    for value in ["", "1", "true", "yes", "enabled"] {
        assert!(env_flag_enabled(value));
    }
}

#[test]
fn normalize_global_shortcut_matches_tauri_syntax() {
    assert_eq!(normalize_global_shortcut("Ctrl + Alt + S"), "ctrl+alt+s");
    assert_eq!(normalize_global_shortcut("ctrl+shift+s"), "ctrl+shift+s");
    for alias in ["Meta", "Windows", "Win", "Super"] {
        let binding = normalize_global_shortcut(&format!("{alias} + Space"));
        let id = shortcut_id_for_hotkey(&binding);
        assert!(id.is_some());
        assert_eq!(id, shortcut_id_for_hotkey("Super+Space"));
    }
    for valid in ["Ctrl + NumpadAdd", "Ctrl + Shift + 1", "Ctrl + Equal"] {
        assert!(shortcut_id_for_hotkey(&normalize_global_shortcut(valid)).is_some());
    }
    for invalid in [
        "Ctrl + +",
        "Ctrl + Shift + !",
        "Ctrl + SS",
        "Ctrl++K",
        "Ctrl + NumpadEqual",
    ] {
        assert!(shortcut_id_for_hotkey(&normalize_global_shortcut(invalid)).is_none());
    }
}

#[test]
fn normalize_hotkey_mode_falls_back_to_toggle() {
    assert_eq!(normalize_hotkey_mode("push_to_talk"), "push_to_talk");
    assert_eq!(normalize_hotkey_mode("toggle"), "toggle");
    assert_eq!(normalize_hotkey_mode("unexpected"), "toggle");
}

#[test]
fn remote_desktop_hotkeys_require_explicit_boolean_opt_in() {
    use super::backend_hotkey_config_from_value;
    use serde_json::json;

    for value in [
        json!({}),
        json!({"remoteDesktopHotkeys": "true"}),
        json!({"remoteDesktopHotkeys": false}),
    ] {
        assert!(!backend_hotkey_config_from_value(&value).remote_desktop_hotkeys);
    }
    assert!(
        backend_hotkey_config_from_value(&json!({"remoteDesktopHotkeys": true}))
            .remote_desktop_hotkeys
    );
}

#[test]
fn desktop_hotkey_toggle_dispatches_backend_toggle_only_on_press() {
    let state = DesktopHotkeyState::new();
    let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
    state.set_registered(
        "ctrl+alt+s".to_string(),
        String::new(),
        false,
        String::new(),
        "toggle".to_string(),
        "registered".to_string(),
    );
    let now = Instant::now();

    assert_eq!(
        state
            .action_for_event(primary_id, ShortcutState::Pressed, now)
            .map(|action| action.path),
        Some("/api/live-mic/toggle")
    );
    assert_eq!(
        state
            .action_for_event(
                primary_id,
                ShortcutState::Pressed,
                now + HOTKEY_DISPATCH_DEBOUNCE - Duration::from_millis(1)
            )
            .map(|action| action.path),
        None
    );
    assert_eq!(
        state
            .action_for_event(
                primary_id,
                ShortcutState::Released,
                now + HOTKEY_DISPATCH_DEBOUNCE
            )
            .map(|action| action.path),
        None
    );
    assert_eq!(
        state
            .action_for_event(
                primary_id,
                ShortcutState::Pressed,
                now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1)
            )
            .map(|action| action.path),
        Some("/api/live-mic/toggle")
    );
}

#[test]
fn desktop_hotkey_capture_suspension_blocks_dispatch() {
    let state = DesktopHotkeyState::new();
    let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
    state.set_registered(
        "ctrl+alt+s".to_string(),
        String::new(),
        false,
        String::new(),
        "toggle".to_string(),
        "registered".to_string(),
    );
    let now = Instant::now();

    state.set_capture_suspended(true, "suspended".to_string());
    let suspended_status = state.status();
    assert!(suspended_status.capture_suspended);
    assert!(!suspended_status.registered);
    assert_eq!(
        state
            .action_for_event(primary_id, ShortcutState::Pressed, now)
            .map(|action| action.path),
        None
    );
    assert_eq!(
        state
            .action_for_event(
                primary_id,
                ShortcutState::Released,
                now + Duration::from_millis(25)
            )
            .map(|action| action.path),
        None
    );

    state.set_capture_suspended(false, "resuming".to_string());
    state.set_registered(
        "ctrl+alt+s".to_string(),
        String::new(),
        false,
        String::new(),
        "toggle".to_string(),
        "registered".to_string(),
    );
    assert!(!state.status().capture_suspended);
    assert_eq!(
        state
            .action_for_event(
                primary_id,
                ShortcutState::Pressed,
                now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1)
            )
            .map(|action| action.path),
        Some("/api/live-mic/toggle")
    );
}

#[test]
fn desktop_hotkey_state_detects_already_registered_config() {
    let state = DesktopHotkeyState::new();
    assert!(!state.is_registered_config("ctrl+alt+s", "", false, "", "toggle"));

    state.set_registered(
        "ctrl+alt+s".to_string(),
        "ctrl+shift+p".to_string(),
        true,
        "ctrl+alt+m".to_string(),
        "toggle".to_string(),
        "registered".to_string(),
    );
    assert!(state.is_registered_config(
        "ctrl+alt+s",
        "ctrl+shift+p",
        true,
        "ctrl+alt+m",
        "toggle"
    ));
    assert!(!state.is_registered_config(
        "ctrl+shift+s",
        "ctrl+shift+p",
        true,
        "ctrl+alt+m",
        "toggle"
    ));
    assert!(!state.is_registered_config(
        "ctrl+alt+s",
        "ctrl+shift+x",
        true,
        "ctrl+alt+m",
        "toggle"
    ));
    assert!(!state.is_registered_config(
        "ctrl+alt+s",
        "ctrl+shift+p",
        true,
        "ctrl+alt+x",
        "toggle"
    ));
    assert!(!state.is_registered_config(
        "ctrl+alt+s",
        "ctrl+shift+p",
        true,
        "ctrl+alt+m",
        "push_to_talk"
    ));

    state.set_capture_suspended(true, "suspended".to_string());
    assert!(!state.is_registered_config(
        "ctrl+alt+s",
        "ctrl+shift+p",
        true,
        "ctrl+alt+m",
        "toggle"
    ));
}

#[test]
fn desktop_hotkey_state_recovers_after_lock_poisoning() {
    let state = DesktopHotkeyState::new();
    let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let _guard = state.inner.lock().expect("hotkey lock");
        panic!("synthetic hotkey state failure");
    }));
    assert!(poisoned.is_err());

    state.set_registered(
        "Ctrl+Alt+Space".to_string(),
        String::new(),
        false,
        String::new(),
        "toggle".to_string(),
        "ready".to_string(),
    );

    let status = state.status();
    assert!(status.registered);
    assert!(status.available);
    assert_eq!(status.hotkey, "Ctrl+Alt+Space");
    assert_eq!(status.message, "ready");
}

#[test]
fn desktop_push_to_talk_accepts_a_hold_right_after_a_short_tap() {
    let state = DesktopHotkeyState::new();
    let id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
    let register = |mode: &str| {
        state.set_registered(
            "ctrl+alt+s".to_string(),
            String::new(),
            false,
            String::new(),
            mode.to_string(),
            "registered".to_string(),
        )
    };
    let now = Instant::now();
    let at = |ms| now + Duration::from_millis(ms);
    register("push_to_talk");
    assert!(state.action_for_event(id, ShortcutState::Pressed, at(0)).is_some());
    assert!(state.action_for_event(id, ShortcutState::Released, at(80)).is_some());
    assert!(state.action_for_event(id, ShortcutState::Pressed, at(200)).is_some());
    assert!(state.action_for_event(id, ShortcutState::Pressed, at(210)).is_none());
    assert!(state.action_for_event(id, ShortcutState::Released, at(900)).is_some());

    // A toggle still ignores a bouncing key.
    register("toggle");
    assert!(state.action_for_event(id, ShortcutState::Pressed, at(2_000)).is_some());
    assert!(state.action_for_event(id, ShortcutState::Pressed, at(2_100)).is_none());
}

#[test]
fn desktop_push_to_talk_keeps_ordered_gesture_identity_across_delayed_dispatch() {
    let state = DesktopHotkeyState::new();
    let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
    let replacement_id = shortcut_id_for_hotkey("ctrl+alt+t").unwrap();
    state.set_registered(
        "ctrl+alt+s".to_string(),
        String::new(),
        false,
        String::new(),
        "push_to_talk".to_string(),
        "registered".to_string(),
    );
    let now = Instant::now();
    let press = state
        .action_for_event(primary_id, ShortcutState::Pressed, now)
        .unwrap();
    // A held key may produce another native press after the debounce window.
    // It must not create a successor gesture that this release cannot own.
    assert_eq!(
        state.action_for_event(
            primary_id,
            ShortcutState::Pressed,
            now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1)
        ),
        None
    );
    state.set_registered(
        "ctrl+alt+t".to_string(),
        String::new(),
        false,
        String::new(),
        "push_to_talk".to_string(),
        "changed".to_string(),
    );
    let release = state
        .action_for_event(
            primary_id,
            ShortcutState::Released,
            now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(2),
        )
        .unwrap();
    // Materialize the release HTTP body first, as occurs when the press
    // worker is still waiting for the overlay or backend startup.
    let release_body = release.request_body(None).unwrap();
    let press_body = press
        .request_body(Some(
            serde_json::json!({"benchmarkHotkeyMarker": {"sampleId": "kept"}}),
        ))
        .unwrap();
    assert_eq!(press.path, "/api/live-mic/start");
    assert_eq!(release.path, "/api/live-mic/stop-request");
    assert_eq!(press_body["benchmarkHotkeyMarker"]["sampleId"], "kept");
    let first_gesture = press_body["pushToTalk"]["gestureId"].as_str().unwrap();
    assert!(uuid::Uuid::parse_str(first_gesture).is_ok());
    assert_eq!(release_body["pushToTalk"]["gestureId"], first_gesture);
    assert!(
        release_body["pushToTalk"]["revision"].as_u64().unwrap()
            > press_body["pushToTalk"]["revision"].as_u64().unwrap()
    );

    let successor = state
        .action_for_event(
            replacement_id,
            ShortcutState::Pressed,
            now + Duration::from_secs(1),
        )
        .unwrap();
    let successor_body = successor.request_body(None).unwrap();
    assert_ne!(successor_body["pushToTalk"]["gestureId"], first_gesture);
    assert!(
        successor_body["pushToTalk"]["revision"].as_u64().unwrap()
            > release_body["pushToTalk"]["revision"].as_u64().unwrap()
    );
    assert_eq!(
        state.action_for_event(
            primary_id,
            ShortcutState::Released,
            now + Duration::from_secs(2)
        ),
        None
    );
    // Capture-mode suspension must not discard the admitted release either.
    state.set_capture_suspended(true, "editing shortcut".to_string());
    let successor_release = state
        .action_for_event(
            replacement_id,
            ShortcutState::Released,
            now + Duration::from_secs(3),
        )
        .unwrap()
        .request_body(None)
        .unwrap();
    assert_eq!(
        successor_release["pushToTalk"]["gestureId"],
        successor_body["pushToTalk"]["gestureId"]
    );
    assert!(
        successor_release["pushToTalk"]["revision"]
            .as_u64()
            .unwrap()
            > successor_body["pushToTalk"]["revision"].as_u64().unwrap()
    );
}

#[test]
fn desktop_hotkey_post_processing_maps_to_dedicated_toggle() {
    let state = DesktopHotkeyState::new();
    let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
    let post_id = shortcut_id_for_hotkey("ctrl+shift+p").unwrap();
    state.set_registered(
        "ctrl+alt+s".to_string(),
        "ctrl+shift+p".to_string(),
        true,
        "ctrl+alt+m".to_string(),
        "push_to_talk".to_string(),
        "registered".to_string(),
    );
    let now = Instant::now();

    assert_eq!(
        state
            .action_for_event(post_id, ShortcutState::Pressed, now)
            .map(|action| action.path),
        Some("/api/live-mic/toggle-post-processing")
    );
    assert_eq!(
        state
            .action_for_event(
                post_id,
                ShortcutState::Released,
                now + Duration::from_millis(25)
            )
            .map(|action| action.path),
        None
    );
    assert_eq!(
        state
            .action_for_event(
                primary_id,
                ShortcutState::Pressed,
                now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1),
            )
            .map(|action| action.path),
        Some("/api/live-mic/start")
    );
}

#[test]
fn live_hotkey_previews_overlay_only_when_starting_capture() {
    assert!(should_show_initializing_overlay_for_hotkey(
        "/api/live-mic/start",
        false
    ));
    assert!(should_show_initializing_overlay_for_hotkey(
        "/api/live-mic/toggle",
        false
    ));
    assert!(should_show_initializing_overlay_for_hotkey(
        "/api/live-mic/toggle-post-processing",
        false
    ));
    assert!(!should_show_initializing_overlay_for_hotkey(
        "/api/live-mic/toggle",
        true
    ));
    assert!(!should_show_initializing_overlay_for_hotkey(
        "/api/meetings/hotkey",
        false
    ));
}

#[test]
fn benchmark_hotkey_marker_is_limited_to_live_mic_start_requests() {
    for path in [
        "/api/live-mic/start",
        "/api/live-mic/start-post-processing",
        "/api/live-mic/toggle",
        "/api/live-mic/toggle-post-processing",
    ] {
        assert!(should_attach_benchmark_hotkey_marker(path, false));
        assert!(!should_attach_benchmark_hotkey_marker(path, true));
    }
    assert!(!should_attach_benchmark_hotkey_marker(
        "/api/meetings/hotkey",
        false
    ));
    assert!(!should_attach_benchmark_hotkey_marker(
        "/api/live-mic/stop-request",
        false
    ));
}

#[test]
fn benchmark_hotkey_run_id_requires_a_non_nil_uuid() {
    assert_eq!(
        normalize_benchmark_uuid("7de1a486-51d4-4f85-9042-b7cbcb30da52"),
        Some("7de1a48651d44f859042b7cbcb30da52".to_string())
    );
    assert_eq!(normalize_benchmark_uuid("not-an-id"), None);
    assert_eq!(
        normalize_benchmark_uuid("00000000-0000-0000-0000-000000000000"),
        None
    );
}

#[test]
fn provider_replay_activation_arm_is_exact_and_consumed_once() {
    let run_id = "7de1a48651d44f859042b7cbcb30da52".to_string();
    let sample_id = "8de1a48651d44f859042b7cbcb30da53".to_string();
    let parsed = super::parse_benchmark_provider_replay_arm(
        &serde_json::json!({
            "runId": run_id,
            "sampleId": sample_id,
            "activationKind": "button",
        }),
        Some(run_id.clone()),
    )
    .expect("valid native activation arm");
    let mut pending = Some(parsed);

    assert_eq!(
        super::take_benchmark_provider_replay_arm_from(
            &mut pending,
            &run_id,
            super::BenchmarkActivationKind::Button,
            false,
        ),
        None
    );
    assert!(pending.is_some());
    assert_eq!(
        super::take_benchmark_provider_replay_arm_from(
            &mut pending,
            &run_id,
            super::BenchmarkActivationKind::Hotkey,
            true,
        ),
        None
    );
    assert!(pending.is_some());
    assert_eq!(
        super::take_benchmark_provider_replay_arm_from(
            &mut pending,
            &run_id,
            super::BenchmarkActivationKind::Button,
            true,
        ),
        Some(Some(sample_id))
    );
    assert!(pending.is_none());
    assert_eq!(
        super::take_benchmark_provider_replay_arm_from(
            &mut pending,
            &run_id,
            super::BenchmarkActivationKind::Button,
            true,
        ),
        Some(None)
    );
}

#[test]
fn provider_replay_activation_arm_rejects_expansion_and_wrong_run() {
    let run_id = "7de1a48651d44f859042b7cbcb30da52".to_string();
    for payload in [
        serde_json::json!({
            "runId": run_id,
            "sampleId": "8de1a48651d44f859042b7cbcb30da53",
            "activationKind": "touch",
        }),
        serde_json::json!({
            "runId": run_id,
            "sampleId": "8de1a48651d44f859042b7cbcb30da53",
            "activationKind": "hotkey",
            "text": "forbidden",
        }),
        serde_json::json!({
            "runId": "9de1a48651d44f859042b7cbcb30da54",
            "sampleId": "8de1a48651d44f859042b7cbcb30da53",
            "activationKind": "hotkey",
        }),
    ] {
        assert!(
            super::parse_benchmark_provider_replay_arm(&payload, Some(run_id.clone())).is_err()
        );
    }
}

#[test]
fn provider_replay_run_id_reaches_only_release_sidecars() {
    let raw = "7de1a486-51d4-4f85-9042-b7cbcb30da52";
    assert_eq!(
        provider_replay_run_id_for_child(raw, true, "sidecar"),
        Some("7de1a48651d44f859042b7cbcb30da52".to_string())
    );
    assert_eq!(
        provider_replay_run_id_for_child(raw, false, "sidecar"),
        None
    );
    assert_eq!(provider_replay_run_id_for_child(raw, true, "source"), None);
    assert_eq!(
        provider_replay_run_id_for_child("not-a-uuid", true, "sidecar"),
        None
    );
    assert_eq!(
        provider_replay_run_id_for_child(
            "00000000-0000-0000-0000-000000000000",
            true,
            "sidecar"
        ),
        None
    );
}

#[cfg(windows)]
#[test]
fn benchmark_hotkey_callback_marker_uses_windows_qpc() {
    *super::lock_unpoisoned(&super::BENCHMARK_PROVIDER_REPLAY_ARM) = None;
    let state = super::BenchmarkHotkeyState {
        run_id: normalize_benchmark_uuid("7de1a486-51d4-4f85-9042-b7cbcb30da52"),
    };
    let marker = state
        .capture_callback_marker(state.callback_qpc_snapshot(), true)
        .expect("benchmark marker contract")
        .expect("Windows QPC marker");
    assert_eq!(marker.marker, "hotkey_received");
    assert_eq!(marker.source, "tauri_global_shortcut");
    assert_eq!(marker.process_id, std::process::id());
    assert!(marker.qpc_ticks > 0);
    assert!(marker.qpc_frequency > 0);
    assert_eq!(
        marker.timestamp_ns,
        ((i128::from(marker.qpc_ticks) * 1_000_000_000_i128) / i128::from(marker.qpc_frequency))
            as i64
    );
    let payload = serde_json::to_value(&marker).expect("serialize marker");
    let fields = payload
        .as_object()
        .expect("marker object")
        .keys()
        .map(String::as_str)
        .collect::<std::collections::BTreeSet<_>>();
    assert_eq!(
        fields,
        std::collections::BTreeSet::from([
            "marker",
            "processId",
            "qpcFrequency",
            "qpcTicks",
            "runId",
            "sampleId",
            "schemaVersion",
            "source",
            "timestampNs",
        ])
    );
}

#[test]
fn live_hotkey_waits_only_for_a_cold_backend_start() {
    assert!(should_wait_for_hotkey_backend(false, true));
    assert!(!should_wait_for_hotkey_backend(false, false));
    assert!(!should_wait_for_hotkey_backend(true, false));
    assert!(!should_wait_for_hotkey_backend(true, true));
}

#[test]
fn desktop_meeting_hotkey_maps_to_confirmation_endpoint() {
    let state = DesktopHotkeyState::new();
    let meeting_id = shortcut_id_for_hotkey(super::DEFAULT_MEETING_HOTKEY).unwrap();
    state.set_registered(
        super::DEFAULT_LIVE_MIC_HOTKEY.to_string(),
        String::new(),
        false,
        super::DEFAULT_MEETING_HOTKEY.to_string(),
        "toggle".to_string(),
        "registered".to_string(),
    );
    let now = Instant::now();
    assert_eq!(state.status().meeting_hotkey, super::DEFAULT_MEETING_HOTKEY);
    assert_eq!(
        state
            .action_for_event(meeting_id, ShortcutState::Pressed, now)
            .map(|action| action.path),
        Some(super::MEETING_HOTKEY_BACKEND_PATH)
    );
    assert_eq!(
        state
            .action_for_event(
                meeting_id,
                ShortcutState::Released,
                now + Duration::from_millis(20)
            )
            .map(|action| action.path),
        None
    );
}

#[test]
fn desktop_hotkey_primary_wins_when_post_processing_hotkey_matches_primary() {
    let state = DesktopHotkeyState::new();
    let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
    state.set_registered(
        "ctrl+alt+s".to_string(),
        "ctrl+alt+s".to_string(),
        true,
        "ctrl+alt+s".to_string(),
        "toggle".to_string(),
        "registered".to_string(),
    );
    let status = state.status();
    assert_eq!(status.post_processing_hotkey, "");
    assert_eq!(
        state
            .action_for_event(primary_id, ShortcutState::Pressed, Instant::now())
            .map(|action| action.path),
        Some("/api/live-mic/toggle")
    );
}

#[test]
fn native_device_observe_only_log_state_summarizes_noisy_events() {
    let mut state = NativeDeviceObserveOnlyLogState::default();
    let event = super::audio_devices::NativeDeviceEvent::new(
        "property_value_changed",
        "capture",
        "unknown",
        "hash",
    );
    let start = Instant::now();

    let first = state.maybe_summary(&event, start).unwrap();
    assert!(first.contains("count=1"));
    assert!(first.contains("last_kind=property_value_changed"));

    assert!(state
        .maybe_summary(
            &event,
            start + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL - Duration::from_millis(1)
        )
        .is_none());
    let by_interval = state
        .maybe_summary(
            &event,
            start + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL + Duration::from_millis(1),
        )
        .unwrap();
    assert!(by_interval.contains("count=3"));

    for i in 4..NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS {
        assert!(state
            .maybe_summary(
                &event,
                start + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL + Duration::from_millis(i),
            )
            .is_none());
    }
    let by_count = state
        .maybe_summary(
            &event,
            start
                + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL
                + Duration::from_millis(NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS),
        )
        .unwrap();
    assert!(by_count.contains("count=1000"));
}

#[test]
fn parse_loopback_backend_url_accepts_localhost_and_default_host() {
    assert_eq!(
        parse_loopback_backend_url("http://127.0.0.1:8765").unwrap(),
        ([127, 0, 0, 1], 8765)
    );
    assert_eq!(
        parse_loopback_backend_url("http://localhost:9999/").unwrap(),
        ([127, 0, 0, 1], 9999)
    );
}

#[test]
fn parse_loopback_backend_url_rejects_non_loopback_host() {
    assert!(parse_loopback_backend_url("http://example.com:8765").is_err());
}

#[test]
fn split_http_response_returns_status_and_body() {
    let response = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"ok\":true}";
    let (status, body) = split_http_response(response).unwrap();

    assert_eq!(status, "HTTP/1.1 200 OK");
    assert_eq!(body, "{\"ok\":true}");
}

#[test]
fn backend_response_reader_enforces_byte_limit() {
    let exact = std::io::Cursor::new(b"12345".to_vec());
    assert_eq!(read_backend_response_limited(exact, 5).unwrap(), "12345");

    let oversized = std::io::Cursor::new(b"123456".to_vec());
    let error = read_backend_response_limited(oversized, 5).unwrap_err();
    assert!(error.contains("exceeded 5 bytes"));
}

#[test]
fn backend_http_allows_cold_start_only_for_live_mic_start_and_toggle_posts() {
    for path in [
        "/api/live-mic/start",
        "/api/live-mic/start-post-processing",
        "/api/live-mic/toggle",
        "/api/live-mic/toggle-post-processing",
    ] {
        assert_eq!(
            super::backend_read_timeout("POST", path),
            Duration::from_secs(10)
        );
        assert_eq!(
            super::backend_read_timeout("GET", path),
            Duration::from_secs(5)
        );
    }
    for path in ["/api/live-mic/stop", "/api/meetings/hotkey"] {
        assert_eq!(
            super::backend_read_timeout("POST", path),
            Duration::from_secs(5)
        );
    }
}

#[test]
fn backend_http_request_without_body_uses_zero_content_length() {
    let request = build_backend_http_request("POST", "/api/live-mic/toggle", 8765, "", "");

    assert!(request.starts_with("POST /api/live-mic/toggle HTTP/1.1\r\n"));
    assert!(request.contains("Host: 127.0.0.1:8765\r\n"));
    assert!(request.contains("Content-Length: 0\r\n"));
    assert!(!request.contains("Content-Type: application/json\r\n"));
    assert!(request.ends_with("\r\n\r\n"));
}

#[test]
fn backend_http_request_with_json_body_includes_token_and_length() {
    let body = r#"{"source":"tauri","flow":"capture"}"#;
    let request =
        build_backend_http_request("POST", "/api/microphones/refresh", 8765, "secret", body);

    assert!(request.contains("X-Scriber-Token: secret\r\n"));
    assert!(request.contains("Content-Type: application/json\r\n"));
    assert!(request.contains(&format!("Content-Length: {}\r\n", body.len())));
    assert!(request.ends_with(body));
}

#[test]
fn backend_shutdown_request_uses_authenticated_runtime_endpoint() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).expect("bind shutdown test server");
    let port = listener
        .local_addr()
        .expect("shutdown server address")
        .port();
    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().expect("accept shutdown request");
        let mut request = Vec::new();
        let mut buffer = [0u8; 1024];
        loop {
            let read = stream.read(&mut buffer).expect("read shutdown request");
            if read == 0 {
                break;
            }
            request.extend_from_slice(&buffer[..read]);
            if request.windows(4).any(|window| window == b"\r\n\r\n") {
                break;
            }
        }
        stream
            .write_all(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}",
            )
            .expect("write shutdown response");
        String::from_utf8(request).expect("shutdown request is utf-8")
    });
    let access = BackendAccess {
        base_url: format!("http://{DEFAULT_HOST}:{port}"),
        session_token: "shutdown-secret".to_string(),
        benchmark_activation_enabled: false,
    };

    let ack =
        request_backend_shutdown(&access, || true, |_| true).expect("shutdown request succeeds");
    assert_eq!(ack, super::ShutdownAck::Confirmed);
    let request = server.join().expect("shutdown test server joins");

    assert!(request.starts_with("POST /api/runtime/shutdown HTTP/1.1\r\n"));
    assert!(request.contains("X-Scriber-Token: shutdown-secret\r\n"));
    assert!(request.contains("Connection: close\r\n"));
}

fn read_http_request_head(stream: &mut std::net::TcpStream) -> Option<String> {
    let mut request = Vec::new();
    let mut buffer = [0u8; 1024];
    loop {
        let read = stream.read(&mut buffer).ok()?;
        if read == 0 {
            return None;
        }
        request.extend_from_slice(&buffer[..read]);
        if request.windows(4).any(|window| window == b"\r\n\r\n") {
            return String::from_utf8(request).ok();
        }
    }
}

#[test]
fn backend_json_reads_reuse_keep_alive_loopback_socket() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).expect("bind keep-alive test server");
    let port = listener.local_addr().expect("server addr").port();
    let accepts = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let accepts_server = std::sync::Arc::clone(&accepts);

    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().expect("accept first connection");
        stream
            .set_read_timeout(Some(Duration::from_secs(3)))
            .unwrap();
        accepts_server.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let mut seen = Vec::new();
        for seq in 1..=2 {
            let req = read_http_request_head(&mut stream).expect("read keep-alive request");
            seen.push(req);
            let body = format!(r#"{{"ok":true,"seq":{seq}}}"#);
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: keep-alive\r\n\r\n{body}",
                body.len()
            );
            stream
                .write_all(response.as_bytes())
                .expect("write keep-alive response");
        }
        seen
    });

    let access = BackendAccess {
        base_url: format!("http://{DEFAULT_HOST}:{port}"),
        session_token: "keep-alive-secret".to_string(),
        benchmark_activation_enabled: false,
    };

    let first = request_backend_json_with_body(&access, "GET", "/api/settings", None)
        .expect("first pooled request succeeds");
    let second = request_backend_json_with_body(&access, "GET", "/api/transcripts/recent", None)
        .expect("second pooled request succeeds");
    clear_pooled_backend_streams(port);

    let seen = server.join().expect("keep-alive server joins");
    assert_eq!(accepts.load(std::sync::atomic::Ordering::SeqCst), 1);
    assert_eq!(first["seq"], 1);
    assert_eq!(second["seq"], 2);
    assert!(seen[0].starts_with("GET /api/settings HTTP/1.1\r\n"));
    assert!(seen[1].starts_with("GET /api/transcripts/recent HTTP/1.1\r\n"));
    assert!(seen[0].contains("Connection: keep-alive\r\n"));
    assert!(seen[1].contains("Connection: keep-alive\r\n"));
}

#[test]
fn backend_json_read_retries_once_on_stale_idle_eof() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).expect("bind stale retry server");
    let port = listener.local_addr().expect("server addr").port();
    let accepts = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let accepts_server = std::sync::Arc::clone(&accepts);
    let (closed_tx, closed_rx) = std::sync::mpsc::sync_channel::<()>(1);

    let server = thread::spawn(move || {
        // First connection answers once with keep-alive, then closes while idle.
        let (mut first_stream, _) = listener.accept().expect("accept first connection");
        accepts_server.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let _ = read_http_request_head(&mut first_stream).expect("read initial request");
        first_stream
            .write_all(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: keep-alive\r\n\r\n{\"ok\":true}",
            )
            .expect("write initial response");
        drop(first_stream);
        let _ = closed_tx.send(());

        // Second connection serves the retried request after the stale socket hits EOF.
        let (mut second_stream, _) = listener.accept().expect("accept retry connection");
        accepts_server.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let req = read_http_request_head(&mut second_stream).expect("read retried request");
        second_stream
            .write_all(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 16\r\nConnection: close\r\n\r\n{\"retried\":true}",
            )
            .expect("write retried response");
        req
    });

    let access = BackendAccess {
        base_url: format!("http://{DEFAULT_HOST}:{port}"),
        session_token: "retry-secret".to_string(),
        benchmark_activation_enabled: false,
    };

    let first = request_backend_json_with_body(&access, "GET", "/api/settings", None)
        .expect("initial request succeeds");
    assert_eq!(first["ok"], true);

    closed_rx
        .recv_timeout(Duration::from_secs(2))
        .expect("server closed idle socket");

    let second = request_backend_json_with_body(&access, "GET", "/api/settings", None)
        .expect("stale idle socket retries once on fresh connection");
    clear_pooled_backend_streams(port);

    let retried_request = server.join().expect("stale retry server joins");
    assert_eq!(accepts.load(std::sync::atomic::Ordering::SeqCst), 2);
    assert_eq!(second["retried"], true);
    assert!(retried_request.starts_with("GET /api/settings HTTP/1.1\r\n"));
}

#[test]
fn backend_json_lost_toggle_ack_never_replays_or_displaces_a_live_read_socket() {
    // Both the warmed socket and any new connections follow the same rule:
    // answer reads, but accept a complete toggle and lose its acknowledgement.
    // Replaying a pooled command would put a POST on each of two sockets.
    fn serve(stream: &mut std::net::TcpStream) -> String {
        stream.set_nonblocking(false).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(4)))
            .unwrap();
        let request = read_http_request_head(stream).expect("complete loopback request");
        assert!(request.contains("Content-Length: 0\r\n"));
        if request.starts_with("GET ") {
            stream
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: keep-alive\r\n\r\n{\"ok\":true}",
                )
                .unwrap();
        } else {
            stream.shutdown(std::net::Shutdown::Write).unwrap();
        }
        request
    }

    for path in [
        "/api/live-mic/toggle",
        "/api/live-mic/toggle-post-processing",
        "/api/live-mic/start",
        "/api/live-mic/stop-request",
    ] {
        let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let access = BackendAccess {
            base_url: format!("http://{DEFAULT_HOST}:{port}"),
            session_token: "loopback-test".into(),
            benchmark_activation_enabled: false,
        };
        let warm = listener.try_clone().unwrap();
        let first_socket = thread::spawn(move || {
            let (mut stream, _) = warm.accept().unwrap();
            assert!(serve(&mut stream).starts_with("GET /api/settings "));
            serve(&mut stream)
        });
        super::request_backend_json(&access, "GET", "/api/settings").unwrap();

        listener.set_nonblocking(true).unwrap();
        let client = thread::spawn(move || {
            let result = super::post_backend_path_with_body(&access, path, None);
            let next = super::request_backend_json(&access, "GET", "/api/transcripts/recent");
            clear_pooled_backend_streams(port);
            (result, next)
        });
        let mut fresh = Vec::new();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !client.is_finished() {
            assert!(Instant::now() < deadline, "client stalled on {path}");
            match listener.accept() {
                Ok((mut stream, _)) => fresh.push(serve(&mut stream)),
                Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(1));
                }
                Err(err) => panic!("loopback accept failed: {err}"),
            }
        }
        let (result, next) = client.join().unwrap();
        let second_on_first = first_socket.join().unwrap();
        let posts = fresh
            .iter()
            .chain([&second_on_first])
            .filter(|request| request.starts_with("POST "))
            .count();
        assert_eq!(posts, 1, "repeated an accepted {path}");
        assert_eq!(
            result.unwrap_err(),
            "backend closed connection before response"
        );
        assert_eq!(next.unwrap()["ok"], true);
        assert!(second_on_first.starts_with("GET /api/transcripts/recent "));
        assert_eq!(fresh.len(), 1);
        assert!(fresh[0].starts_with(&format!("POST {path} HTTP/1.1\r\n")));
        assert!(fresh[0].contains("Connection: close\r\n"));
    }
}

#[test]
fn backend_json_commands_do_not_seed_the_read_pool_even_if_the_peer_offers_keep_alive() {
    let listener = TcpListener::bind((DEFAULT_HOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let access = BackendAccess {
        base_url: format!("http://{DEFAULT_HOST}:{port}"),
        session_token: "loopback-test".into(),
        benchmark_activation_enabled: false,
    };
    let path = "/api/microphones/refresh";
    let body = serde_json::json!({"source":"tauri","flow":"capture"});
    let expected =
        build_backend_http_request("POST", path, port, &access.session_token, &body.to_string());
    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(3)))
            .unwrap();
        let mut request = vec![0; expected.len()];
        stream.read_exact(&mut request).unwrap();
        assert_eq!(request, expected.as_bytes());
        stream
            .write_all(
                b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: keep-alive\r\n\r\n{\"ok\":true}",
            )
            .unwrap();
    });
    let result = super::post_backend_path_with_body(&access, path, Some(&body));
    server.join().unwrap();
    assert_eq!(result.unwrap()["ok"], true);
    assert!(super::take_pooled_backend_stream(port).is_none());
}

#[test]
fn backend_http_response_parses_chunked_encoding_and_enforces_limit() {
    let raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n7\r\n{\"ok\": \r\n5\r\ntrue}\r\n0\r\n\r\n";
    let mut cursor = std::io::Cursor::new(raw.to_vec());
    let parsed = read_backend_http_response(&mut cursor, 1024).expect("chunked response parses");
    assert_eq!(parsed.status, "HTTP/1.1 200 OK");
    assert_eq!(parsed.body, "{\"ok\": true}");
    assert!(parsed.keep_alive);

    let mut oversized_cursor = std::io::Cursor::new(raw.to_vec());
    match read_backend_http_response(&mut oversized_cursor, 20) {
        Err(PooledResponseError::Fatal(msg)) => assert!(msg.contains("exceeded 20 bytes")),
        other => panic!("expected fatal byte-limit error, got {:?}", other.is_ok()),
    }
}

#[test]
fn backend_http_response_marks_zero_byte_eof_stale_and_partial_eof_fatal() {
    let mut empty = std::io::Cursor::new(Vec::<u8>::new());
    assert!(matches!(
        read_backend_http_response(&mut empty, 1024),
        Err(PooledResponseError::StaleConnection(_))
    ));

    let partial = b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n{\"ok\":";
    let mut partial_cursor = std::io::Cursor::new(partial.to_vec());
    assert!(matches!(
        read_backend_http_response(&mut partial_cursor, 1024),
        Err(PooledResponseError::Fatal(_))
    ));

    let close_resp =
        b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}";
    let mut close_cursor = std::io::Cursor::new(close_resp.to_vec());
    let parsed =
        read_backend_http_response(&mut close_cursor, 1024).expect("close response parses");
    assert!(!parsed.keep_alive);
}

#[test]
fn shell_ipc_env_pairs_are_added_only_when_configured() {
    assert!(shell_ipc_env_pairs(None).is_empty());

    let config = shell_ipc::ShellIpcConfig {
        pipe_name: r"\\.\pipe\scriber-shell-test".to_string(),
        token: "secret-token".to_string(),
    };
    let pairs = shell_ipc_env_pairs(Some(&config));

    assert_eq!(pairs.len(), 3);
    assert!(pairs.contains(&(SHELL_IPC_PIPE_ENV, config.pipe_name.clone())));
    assert!(pairs.contains(&(SHELL_IPC_TOKEN_ENV, config.token.clone())));
    assert!(pairs.contains(&(SHELL_IPC_API_VERSION_ENV, "1".to_string())));
}

#[test]
fn shell_menu_item_filter_accepts_only_owned_items() {
    assert!(is_shell_menu_item(MENU_ITEM_SHOW_WINDOW));
    assert!(is_shell_menu_item(MENU_ITEM_RESTART_BACKEND));
    assert!(is_shell_menu_item(MENU_ITEM_REFRESH_RECENT));
    assert!(is_shell_menu_item(MENU_ITEM_QUIT));
    assert!(is_shell_menu_item(&format!(
        "{MENU_ITEM_COPY_TRANSCRIPT_PREFIX}mic-00001"
    )));
    assert!(!is_shell_menu_item("copy"));
}

#[test]
fn classic_menu_and_tray_panel_open_the_same_workspaces() {
    use super::win32_tray_panel_render::{build_layout, TrayPanelModel, TrayPanelView};

    let panel = build_layout(&TrayPanelModel::default(), TrayPanelView::Main, 480.0);
    for section in ["meetings", "file", "youtube", "podcasts", "settings"] {
        let action = format!("open_{section}");
        let page = super::TRAY_PAGES.iter().find(|page| page.action == action).unwrap();
        assert_eq!(page.path, format!("/{section}"));
        assert_eq!(page.menu_id, format!("scriber-open-{section}"));
        assert!(is_shell_menu_item(page.menu_id));
        assert!(!is_shell_menu_item(&action));
        assert_eq!(panel.action(panel.target_for(&action)), Some(action.as_str()));
    }
    assert!(!is_shell_menu_item("scriber-open-unknown"));
}

#[test]
fn tray_previews_stay_plain_and_only_current_available_text_can_be_copied() {
    let payload = serde_json::json!({"items":[
        {"id":"../unsafe","status":"completed","preview":"ignored"},
        {"id":"waiting","status":"processing","preview":"ignored"},
        {"id":"one","type":"mic","status":"completed","preview":"  Tea\n\t&\u{202e} Coffee\u{0}  ","duration":"00:12","contentAvailable":true},
        {"id":"one","status":"completed","preview":"duplicate"},
        {"id":"empty","status":"completed","contentAvailable":false,"title":"Do not substitute a title"},
        {"id":"missing","status":"completed","contentUnavailable":true,"contentAvailable":true,"preview":"Stale cached text"},
        {"id":"long","type":"youtube","status":"completed","preview":"🎤".repeat(90),"contentAvailable":true}
    ]});
    let items = super::recent_menu_entries(&payload, true).unwrap();
    assert_eq!(items.len(), 4);
    assert_eq!(items[0].id, "one");
    assert_eq!(items[0].label, "Tea & Coffee");
    assert_eq!(items[0].detail, "Mikrofon  ·  00:12");
    assert!(items[0].available);
    assert!(!items[1].available);
    assert_eq!(items[1].label, "Leeres Transkript");
    assert!(!items[2].available);
    assert_eq!(items[2].label, "Transkript nicht verfügbar");
    assert_eq!(items[3].label.chars().count(), 72);
    assert!(items[3].label.ends_with('…'));
    assert!(super::recent_menu_entries(&serde_json::json!({}), false).is_none());
}

#[test]
fn recent_transcript_ids_filter_invalid_ids_status_and_limit() {
    let mut items = vec![
        serde_json::json!({
            "id": "mic-failed",
            "status": "failed",
            "title": "Failed transcript",
            "date": "Today",
            "type": "mic"
        }),
        serde_json::json!({
            "id": "../secret",
            "status": "completed",
            "title": "Path traversal",
            "date": "Today",
            "type": "mic"
        }),
        serde_json::json!({
            "id": "bad?id=1",
            "status": "completed",
            "title": "Query id",
            "date": "Today",
            "type": "mic"
        }),
    ];
    for index in 0..(TRAY_RECENT_TRANSCRIPT_LIMIT + 2) {
        items.push(serde_json::json!({
            "id": format!("mic-{index:05}"),
            "status": "completed",
            "title": format!("Transcript {index}"),
            "date": "Today",
            "type": "mic"
        }));
    }
    let value = serde_json::json!({ "items": items });

    let ids = recent_transcript_ids_from_value(&value).expect("transcript ids");

    assert_eq!(ids.len(), TRAY_RECENT_TRANSCRIPT_LIMIT);
    assert!(ids.iter().all(|id| is_safe_transcript_id(id)));
    assert_eq!(ids[0], "mic-00000");
    assert_eq!(ids.last().map(String::as_str), Some("mic-00004"));
    assert!(!ids.iter().any(|id| id == "mic-failed"));
}

#[test]
fn recent_transcript_ids_reject_missing_items_array() {
    let err = recent_transcript_ids_from_value(&serde_json::json!({"items": null}))
        .expect_err("missing items must be rejected");

    assert_eq!(err, "backend transcript list did not include items");
}

#[test]
fn transcript_ids_allow_only_safe_path_characters() {
    assert!(is_safe_transcript_id("mic-00001"));
    assert!(is_safe_transcript_id(
        "550e8400-e29b-41d4-a716-446655440000"
    ));
    assert!(!is_safe_transcript_id(""));
    assert!(!is_safe_transcript_id("../secret"));
    assert!(!is_safe_transcript_id("bad?id=1"));
    assert!(!is_safe_transcript_id(&"x".repeat(161)));
}

#[test]
fn tray_copy_requires_the_selected_id_and_completed_nonempty_content() {
    let mut value =
        serde_json::json!({"id": "mic-1", "status": "completed", "content": "  final\ntext  "});
    assert_eq!(
        super::validated_tray_copy_content(&value, "mic-1"),
        Ok("  final\ntext  ")
    );
    assert_eq!(
        super::validated_tray_copy_content(&value, "mic-2"),
        Err("transcript_unavailable")
    );
    for status in ["recording", "processing", "failed", "stopped"] {
        value["status"] = serde_json::json!(status);
        assert_eq!(
            super::validated_tray_copy_content(&value, "mic-1"),
            Err("transcript_not_completed")
        );
    }
    value["status"] = serde_json::json!("completed");
    value["content"] = serde_json::json!("before\0after");
    assert_eq!(
        super::validated_tray_copy_content(&value, "mic-1"),
        Err("transcript_unsupported_text")
    );
    value["content"] = serde_json::json!(" \r\n ");
    assert_eq!(
        super::validated_tray_copy_content(&value, "mic-1"),
        Err("transcript_empty")
    );
    assert_eq!(
        super::validated_tray_copy_content(&serde_json::json!({}), "mic-1"),
        Err("transcript_unavailable")
    );
}

#[test]
fn clipboard_open_retries_transient_contention_with_a_strict_wait_limit() {
    for (unavailable_attempts, expected_success, expected_attempts) in
        [(0, true, 1), (3, true, 4), (usize::MAX, false, 10)]
    {
        let mut attempts = 0;
        let mut waits = Vec::new();
        let opened = super::retry_clipboard_open(
            || {
                attempts += 1;
                attempts > unavailable_attempts
            },
            |delay| waits.push(delay),
        );
        assert_eq!(opened, expected_success);
        assert_eq!(attempts, expected_attempts);
        assert_eq!(
            waits,
            vec![Duration::from_millis(20); expected_attempts - 1]
        );
    }
}

#[cfg(windows)]
#[test]
fn tray_clipboard_rejects_a_missing_owner_without_touching_the_clipboard() {
    assert_eq!(
        super::copy_text_to_clipboard_with_owner(std::ptr::null_mut(), "fixture"),
        Err("clipboard owner window unavailable".to_string())
    );
}

#[test]
fn tray_click_opens_custom_panel() {
    assert!(should_show_tray_panel_for_click(
        MouseButton::Left,
        Some(MouseButtonState::Up)
    ));
    assert!(should_show_tray_panel_for_click(MouseButton::Left, None));
    assert!(!should_show_tray_panel_for_click(
        MouseButton::Left,
        Some(MouseButtonState::Down)
    ));
    assert!(should_show_tray_panel_for_click(
        MouseButton::Right,
        Some(MouseButtonState::Up)
    ));
}

#[test]
fn desktop_taskbar_icon_uses_the_high_resolution_contrast_safe_identity() {
    let desktop_icon = desktop_window_icon_image();
    let tray_icon = tray_icon_image(TrayIconKind::Normal, 1.0);

    assert_eq!(desktop_icon.width(), 256);
    assert_eq!(desktop_icon.height(), 256);
    assert_eq!(desktop_icon.rgba().len(), 256 * 256 * 4);
    assert_eq!(tray_icon.width(), 16);
    assert_eq!(tray_icon.height(), 16);
}

#[test]
fn tray_icon_uses_a_native_raster_for_common_windows_scale_factors() {
    for (scale_factor, expected_size) in [
        (1.0, 16),
        (1.25, 20),
        (1.5, 24),
        (1.75, 28),
        (2.0, 32),
        (2.25, 36),
        (2.5, 40),
        (3.0, 48),
    ] {
        assert_eq!(tray_icon_size_for_scale_factor(scale_factor), expected_size);
        let icon = tray_icon_image(TrayIconKind::Normal, scale_factor);
        assert_eq!(icon.width(), expected_size);
        assert_eq!(icon.height(), expected_size);
        assert_eq!(
            icon.rgba().len(),
            (expected_size * expected_size * 4) as usize
        );
    }
}

#[cfg(windows)]
#[test]
fn bundled_ico_builds_process_lifetime_big_and_small_win32_icons() {
    let ico = include_bytes!("../../icons/icon.ico");
    let big_bits =
        ico_resource_bits_for_size(ico, WINDOWS_TASKBAR_ICON_SIZE).expect("256px frame");
    let small_bits =
        ico_resource_bits_for_size(ico, WINDOWS_TITLEBAR_ICON_SIZE).expect("32px frame");

    assert!(big_bits.starts_with(b"\x89PNG\r\n\x1a\n"));
    assert!(small_bits.starts_with(b"\x89PNG\r\n\x1a\n"));

    let native = native_windows_window_icons().expect("native Windows icons");
    assert!(!native.big.raw().is_null());
    assert!(!native.small.raw().is_null());
    assert_ne!(native.big.raw(), native.small.raw());
}

#[cfg(windows)]
#[test]
fn ico_frame_parser_rejects_out_of_bounds_resource_data() {
    let mut ico = vec![0_u8; 22];
    ico[2] = 1; // ICO resource type.
    ico[4] = 1; // One directory entry.
    ico[6] = 32;
    ico[7] = 32;
    ico[14..18].copy_from_slice(&8_u32.to_le_bytes());
    ico[18..22].copy_from_slice(&22_u32.to_le_bytes());

    let error = ico_resource_bits_for_size(&ico, 32).expect_err("invalid resource range");
    assert!(error.contains("outside the ICO resource"));
}

#[test]
fn tray_mic_actions_never_reinterpret_a_stop_as_a_start() {
    use super::TrayMicCommand;
    for (action, path) in [
        ("start_live", "/api/live-mic/start"),
        (" stop_live ", "/api/live-mic/stop-request"),
        ("toggle_live", "/api/live-mic/toggle"),
    ] {
        assert_eq!(TrayMicCommand::from_action(action).unwrap().path(), path);
    }
    assert!(TrayMicCommand::from_action("open_meetings").is_none());
    assert!(super::is_shell_menu_item(super::MENU_ITEM_STOP_LIVE));
}

#[test]
fn meeting_and_mic_status_clear_only_their_own_activity() {
    use super::TrayMeetingState;
    let mut state = TrayStatusInner::default();
    state.apply_recording_status(true, Some("meeting-recording"));
    state.apply_recording_status(false, Some("idle"));
    let meeting = TrayStatus::from(&state);
    assert!(!meeting.recording_active);
    assert_eq!(meeting.meeting_state, Some(TrayMeetingState::Recording));
    assert_eq!(tray_icon_kind(&meeting), TrayIconKind::Recording);
    assert_eq!(
        tray_tooltip(&meeting, UiLocale::De),
        "Scriber zeichnet das Meeting auf"
    );
    let payload = serde_json::to_value(&meeting).unwrap();
    assert_eq!(payload["meetingState"], "recording");
    assert_eq!(payload["recordingActive"], false);

    state.apply_recording_status(true, Some("meeting-paused"));
    state.apply_recording_status(false, Some("meeting-unknown"));
    let paused = TrayStatus::from(&state);
    assert_eq!(tray_icon_kind(&paused), TrayIconKind::Normal);
    assert_eq!(tray_tooltip(&paused, UiLocale::En), "Scriber · Meeting paused");

    state.apply_recording_status(true, Some("recording"));
    state.apply_recording_status(false, Some("meeting-finalizing"));
    assert_eq!(state.meeting_state, Some(TrayMeetingState::Processing));
    state.apply_recording_status(false, Some("meeting-idle"));
    assert_eq!(state.meeting_state, None);
    assert!(state.recording_active);
    assert_eq!(state.recording_mode, "recording");
}

#[test]
fn a_hidden_overlay_does_not_remove_the_stop_retry() {
    let mut state = TrayStatusInner::default();
    state.apply_recording_status(true, Some("cleanup"));
    state.apply_overlay_status(false, "idle");
    assert_eq!(state.recording_mode, "cleanup");
    assert!(state.recording_active);

    state.apply_recording_status(false, Some("idle"));
    assert!(!state.recording_active);
    state.apply_overlay_status(true, "recording");
    assert_eq!(state.recording_mode, "recording");
}

#[test]
fn tray_icon_state_prioritizes_recording_then_update_then_normal() {
    let normal = TrayStatus::from(&TrayStatusInner::default());
    assert_eq!(tray_icon_kind(&normal), TrayIconKind::Normal);

    let update = TrayStatus::from(&TrayStatusInner {
        update_available: true,
        ..TrayStatusInner::default()
    });
    assert_eq!(tray_icon_kind(&update), TrayIconKind::Update);

    let installing = TrayStatus::from(&TrayStatusInner {
        update_owner: Some(super::desktop_update::Owner::NativeTray),
        ..TrayStatusInner::default()
    });
    assert_eq!(tray_icon_kind(&installing), TrayIconKind::Update);

    let recording_during_update = TrayStatus::from(&TrayStatusInner {
        recording_active: true,
        update_available: true,
        update_owner: Some(super::desktop_update::Owner::Main),
        ..TrayStatusInner::default()
    });
    assert_eq!(
        tray_icon_kind(&recording_during_update),
        TrayIconKind::Recording
    );
}

#[test]
fn tray_status_skips_unchanged_updates_but_preserves_each_public_transition() {
    let state = TrayState::default();
    for _ in 0..100 {
        let (status, changed) = state.update(|inner| inner.recording_active = false);
        assert!(!changed);
        assert!(!status.recording_active);
    }
    assert!(state.update(|inner| inner.recording_active = true).1);
    assert!(!state.update(|inner| inner.recording_active = true).1);
    assert!(
        state
            .update(|inner| inner.recording_mode = "meeting".into())
            .1
    );
    assert!(state.update(|inner| inner.update_available = true).1);
    assert!(
        state
            .update(|inner| inner.update_owner = Some(super::desktop_update::Owner::Main))
            .1
    );
    assert!(
        state
            .update(|inner| inner.update_version = Some("1.2.3".into()))
            .1
    );
    assert!(
        state
            .update(|inner| inner.update_message = "Installing".into())
            .1
    );
    let (status, changed) = state.update(|_| {});
    assert!(!changed);
    assert!(status.recording_active && status.update_available && status.update_installing);
    assert_eq!(status.recording_mode, "meeting");
    assert_eq!(status.update_version.as_deref(), Some("1.2.3"));
    assert_eq!(status.update_message, "Installing");
}

#[test]
fn tray_tooltip_uses_the_selected_interface_locale() {
    let recording = TrayStatus::from(&TrayStatusInner {
        recording_active: true,
        ..TrayStatusInner::default()
    });
    assert_eq!(tray_tooltip(&recording, UiLocale::De), "Scriber nimmt auf");
    assert_eq!(
        tray_tooltip(&recording, UiLocale::En),
        "Scriber is recording"
    );

    let update = TrayStatus::from(&TrayStatusInner {
        update_available: true,
        update_version: Some("0.5.33".to_string()),
        ..TrayStatusInner::default()
    });
    assert_eq!(
        tray_tooltip(&update, UiLocale::De),
        "Scriber 0.5.33 kann installiert werden"
    );
    assert_eq!(
        tray_tooltip(&update, UiLocale::En),
        "Scriber 0.5.33 is ready to install"
    );
}

#[test]
fn only_main_window_close_is_routed_to_the_tray() {
    assert!(should_hide_window_instead_of_closing("main"));
    assert!(!should_hide_window_instead_of_closing("tray-panel"));
    assert!(!should_hide_window_instead_of_closing("recording-overlay"));
}

fn unique_test_dir(label: &str) -> PathBuf {
    std::env::temp_dir().join(format!("scriber-{label}-{}", unique_test_id()))
}

fn unique_test_id() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    format!("{}-{nanos}", std::process::id())
}
