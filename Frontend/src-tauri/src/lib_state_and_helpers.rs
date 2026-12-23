fn take_benchmark_provider_replay_arm(
    run_id: &str,
    activation_kind: BenchmarkActivationKind,
    provider_replay_allowed: bool,
) -> Option<Option<String>> {
    let mut pending = lock_unpoisoned(&BENCHMARK_PROVIDER_REPLAY_ARM);
    take_benchmark_provider_replay_arm_from(
        &mut pending,
        run_id,
        activation_kind,
        provider_replay_allowed,
    )
}

fn take_benchmark_provider_replay_arm_from(
    pending: &mut Option<BenchmarkProviderReplayArm>,
    run_id: &str,
    activation_kind: BenchmarkActivationKind,
    provider_replay_allowed: bool,
) -> Option<Option<String>> {
    match pending.as_ref() {
        None => Some(None),
        Some(armed)
            if provider_replay_allowed
                && armed.run_id == run_id
                && armed.activation_kind == activation_kind =>
        {
            let sample_id = armed.sample_id.clone();
            pending.take();
            Some(Some(sample_id))
        }
        Some(_) => None,
    }
}

fn parse_benchmark_provider_replay_arm(
    payload: &Value,
    configured_run_id: Option<String>,
) -> Result<BenchmarkProviderReplayArm, String> {
    let object = payload
        .as_object()
        .ok_or_else(|| "benchmark activation arm must be an object".to_string())?;
    let expected = ["activationKind", "runId", "sampleId"]
        .into_iter()
        .collect::<std::collections::BTreeSet<_>>();
    if object
        .keys()
        .map(String::as_str)
        .collect::<std::collections::BTreeSet<_>>()
        != expected
    {
        return Err("benchmark activation arm contains unsupported fields".to_string());
    }
    let configured =
        configured_run_id.ok_or_else(|| "benchmark activation arm is disabled".to_string())?;
    let run_id = normalize_benchmark_uuid(
        object
            .get("runId")
            .and_then(Value::as_str)
            .unwrap_or_default(),
    )
    .ok_or_else(|| "benchmark activation run id is invalid".to_string())?;
    if run_id != configured {
        return Err("benchmark activation run id does not match this runtime".to_string());
    }
    let sample_id = normalize_benchmark_uuid(
        object
            .get("sampleId")
            .and_then(Value::as_str)
            .unwrap_or_default(),
    )
    .ok_or_else(|| "benchmark activation sample id is invalid".to_string())?;
    let activation_kind = BenchmarkActivationKind::parse(
        object
            .get("activationKind")
            .and_then(Value::as_str)
            .unwrap_or_default(),
    )
    .ok_or_else(|| "benchmark activation kind is invalid".to_string())?;
    Ok(BenchmarkProviderReplayArm {
        run_id,
        sample_id,
        activation_kind,
    })
}

pub(crate) fn arm_benchmark_provider_replay_activation(payload: &Value) -> Result<Value, String> {
    let armed = parse_benchmark_provider_replay_arm(
        payload,
        normalize_benchmark_uuid(&env::var(TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV).unwrap_or_default()),
    )?;
    let activation_kind = armed.activation_kind.as_str();
    *lock_unpoisoned(&BENCHMARK_PROVIDER_REPLAY_ARM) = Some(armed);
    Ok(json!({
        "armed": true,
        "activationKind": activation_kind,
    }))
}

fn normalize_benchmark_uuid(raw: &str) -> Option<String> {
    Uuid::parse_str(raw.trim())
        .ok()
        .filter(|value| !value.is_nil())
        .map(|value| value.simple().to_string())
}

fn benchmark_activation_enabled() -> bool {
    normalize_benchmark_uuid(&env::var(TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV).unwrap_or_default())
        .is_some()
}

fn provider_replay_run_id_for_child(
    raw: &str,
    release_build: bool,
    launch_kind: &str,
) -> Option<String> {
    if !release_build || launch_kind != "sidecar" {
        return None;
    }
    normalize_benchmark_uuid(raw)
}

#[cfg(windows)]
fn query_performance_marker() -> Option<(i64, i64, i64)> {
    let mut ticks = 0_i64;
    let mut frequency = 0_i64;
    unsafe {
        if QueryPerformanceCounter(&mut ticks) == 0
            || QueryPerformanceFrequency(&mut frequency) == 0
        {
            return None;
        }
    }
    if ticks <= 0 || frequency <= 0 {
        return None;
    }
    let timestamp_ns = ((i128::from(ticks) * 1_000_000_000_i128) / i128::from(frequency))
        .try_into()
        .ok()?;
    Some((ticks, frequency, timestamp_ns))
}

#[cfg(not(windows))]
fn query_performance_marker() -> Option<(i64, i64, i64)> {
    None
}

fn lock_unpoisoned<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    match mutex.lock() {
        Ok(guard) => guard,
        Err(poisoned) => {
            mutex.clear_poison();
            poisoned.into_inner()
        }
    }
}
const NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS: u64 = 1000;
const NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL: Duration = Duration::from_secs(900);
const MAIN_WINDOW_LABEL: &str = "main";
const MAIN_WINDOW_BROWSER_ARGS: &str =
    "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection,BackForwardCache,SpareRendererForSitePerProcess";
static EXPLICIT_SHELL_EXIT_REQUESTED: AtomicBool = AtomicBool::new(false);
const TRAY_ID: &str = "scriber-tray";
const TRAY_PANEL_LABEL: &str = "tray-panel";
const TRAY_STATUS_EVENT: &str = "scriber-tray-status";
const TRAY_NAVIGATE_EVENT: &str = "scriber-navigate";
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_WIDTH: f64 = 386.0;
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_HEIGHT: f64 = 668.0;
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_MARGIN: f64 = 14.0;
const MENU_ITEM_SHOW_WINDOW: &str = "scriber-show-window";
const MENU_ITEM_START_LIVE: &str = "scriber-start-live";
const MENU_ITEM_STOP_LIVE: &str = "scriber-stop-live";

// Only these destinations can be requested by tray IPC. Keep the operating
// system's menu identifiers separate from the panel's action names.
struct TrayPage {
    menu_id: &'static str,
    action: &'static str,
    path: &'static str,
    label: &'static str,
    label_de: &'static str,
}

const TRAY_PAGES: &[TrayPage] = &[
    TrayPage {
        menu_id: "scriber-open-meetings",
        action: "open_meetings",
        path: "/meetings",
        label: "Meetings",
        label_de: "Meetings",
    },
    TrayPage {
        menu_id: "scriber-open-file",
        action: "open_file",
        path: "/file",
        label: "Transcribe file",
        label_de: "Datei transkribieren",
    },
    TrayPage {
        menu_id: "scriber-open-youtube",
        action: "open_youtube",
        path: "/youtube",
        label: "YouTube",
        label_de: "YouTube",
    },
    TrayPage {
        menu_id: "scriber-open-podcasts",
        action: "open_podcasts",
        path: "/podcasts",
        label: "Podcasts",
        label_de: "Podcasts",
    },
    TrayPage {
        menu_id: "scriber-open-settings",
        action: "open_settings",
        path: "/settings",
        label: "Settings",
        label_de: "Einstellungen",
    },
];

const MENU_ITEM_INSTALL_UPDATE: &str = "scriber-install-update";
const MENU_ITEM_RESTART_BACKEND: &str = "scriber-restart-backend";
const MENU_ITEM_REFRESH_RECENT: &str = "scriber-refresh-recent";
const MENU_ITEM_QUIT: &str = "scriber-quit";
const MENU_ITEM_COPY_TRANSCRIPT_PREFIX: &str = "scriber-copy-transcript-";
const MIN_MAIN_WINDOW_VISIBLE_PX: i32 = 96;
const TRAY_RECENT_TRANSCRIPT_LIMIT: usize = 5;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

#[derive(Debug, Default)]
struct TrayState {
    inner: Mutex<TrayStatusInner>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum UiLocale {
    De,
    En,
}

impl UiLocale {
    fn parse(value: &str) -> Result<Self, String> {
        match value.trim().to_ascii_lowercase().as_str() {
            "de" => Ok(Self::De),
            "en" => Ok(Self::En),
            _ => Err("unsupported interface locale".to_string()),
        }
    }
}

#[derive(Debug)]
struct UiLocaleState {
    inner: Mutex<UiLocale>,
}

impl Default for UiLocaleState {
    fn default() -> Self {
        Self {
            inner: Mutex::new(UiLocale::En),
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub(crate) enum TrayMeetingState {
    Starting,
    Recording,
    Paused,
    Processing,
}

impl TrayMeetingState {
    /// While a finished meeting is transcribed, its microphone is free again.
    pub(crate) fn uses_microphone(self) -> bool {
        self != Self::Processing
    }
}

#[derive(Debug, Clone)]
struct TrayStatusInner {
    recording_active: bool,
    recording_mode: String,
    meeting_state: Option<TrayMeetingState>,
    update_available: bool,
    update_owner: Option<desktop_update::Owner>,
    update_version: Option<String>,
    update_message: String,
}

impl Default for TrayStatusInner {
    fn default() -> Self {
        Self {
            recording_active: false,
            recording_mode: "idle".to_string(),
            meeting_state: None,
            update_available: false,
            update_owner: None,
            update_version: None,
            update_message: String::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct TrayStatus {
    recording_active: bool,
    recording_mode: String,
    meeting_state: Option<TrayMeetingState>,
    update_available: bool,
    update_installing: bool,
    update_version: Option<String>,
    update_message: String,
}

impl From<&TrayStatusInner> for TrayStatus {
    fn from(value: &TrayStatusInner) -> Self {
        Self {
            recording_active: value.recording_active,
            recording_mode: value.recording_mode.clone(),
            meeting_state: value.meeting_state,
            update_available: value.update_available,
            update_installing: value.update_owner.is_some(),
            update_version: value.update_version.clone(),
            update_message: value.update_message.clone(),
        }
    }
}

impl TrayState {
    fn update(&self, update: impl FnOnce(&mut TrayStatusInner)) -> (TrayStatus, bool) {
        let mut inner = lock_unpoisoned(&self.inner);
        let previous = TrayStatus::from(&*inner);
        update(&mut inner);
        let status = TrayStatus::from(&*inner);
        let changed = status != previous;
        (status, changed)
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TrayUpdateStatusInput {
    available: bool,
    installing: bool,
    version: Option<String>,
    message: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BackendStatus {
    base_url: String,
    running: bool,
    ready: bool,
    starting: bool,
    managed: bool,
    #[serde(skip_serializing)]
    pid: Option<u32>,
    message: String,
    runtime_mode: String,
    launch_kind: String,
}

#[derive(Default)]
struct BackendStatusChangeTracker {
    previous: Option<BackendStatus>,
}

impl BackendStatusChangeTracker {
    fn observe(&mut self, status: &BackendStatus) -> bool {
        let unchanged = self.previous.as_ref().is_some_and(|previous| {
            previous.ready == status.ready
                && previous.running == status.running
                && previous.starting == status.starting
                && previous.base_url == status.base_url
        });
        if unchanged {
            return false;
        }
        self.previous = Some(status.clone());
        true
    }
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BackendAccess {
    base_url: String,
    session_token: String,
    benchmark_activation_enabled: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ShellMenuSmokeAction {
    ShowWindow,
    CopyRecent,
    HotkeyPress,
    HotkeyRelease,
    OverlayInitializing,
    OverlayRecording,
    OverlayTranscribing,
    OverlayHide,
    Quit,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopAutostartStatus {
    enabled: bool,
    available: bool,
    message: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopHotkeyStatus {
    registered: bool,
    available: bool,
    hotkey: String,
    post_processing_hotkey: String,
    meeting_hotkey: String,
    mode: String,
    message: String,
    capture_suspended: bool,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct PendingNavigation {
    navigation_id: u64,
    path: String,
}

#[derive(Default)]
struct PendingNavigationStateInner {
    next_navigation_id: u64,
    pending: Option<PendingNavigation>,
}

#[derive(Default)]
struct PendingNavigationState {
    inner: Mutex<PendingNavigationStateInner>,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct YoutubeDeepLinkRequest {
    video_id: String,
    title: Option<String>,
    channel: Option<String>,
}

#[cfg(windows)]
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct SingleInstanceDeepLinkEnvelope {
    created_at_ms: u128,
    request: YoutubeDeepLinkRequest,
}

impl PendingNavigationState {
    fn queue(&self, path: &str) -> PendingNavigation {
        let mut state = lock_unpoisoned(&self.inner);
        state.next_navigation_id = state.next_navigation_id.wrapping_add(1).max(1);
        let navigation = PendingNavigation {
            navigation_id: state.next_navigation_id,
            path: path.to_string(),
        };
        state.pending = Some(navigation.clone());
        navigation
    }

    fn pending(&self) -> Option<PendingNavigation> {
        lock_unpoisoned(&self.inner).pending.clone()
    }

    fn acknowledge(&self, navigation_id: u64) -> bool {
        let mut state = lock_unpoisoned(&self.inner);
        if state.pending.as_ref().map(|item| item.navigation_id) == Some(navigation_id) {
            state.pending = None;
            true
        } else {
            false
        }
    }
}

struct BackendLaunchConfig {
    resource_dir: Option<PathBuf>,
    app_version: String,
}

struct BackendState {
    base_url: String,
    port: u16,
    child: Option<Child>,
    job: Option<BackendJob>,
    started_at: Option<Instant>,
    unhealthy_since: Option<Instant>,
    last_ready_at: Option<Instant>,
    message: String,
    launch_kind: String,
    launch_config: Option<BackendLaunchConfig>,
    session_token: String,
    shell_ipc_config: Option<shell_ipc::ShellIpcConfig>,
    /// Generation of the termination currently running outside the state lock.
    /// While set, the managed child has been detached for a blocking stop and no
    /// caller may probe, attach to, or spawn a backend on this shell's port.
    terminating: Option<u64>,
    termination_generation: u64,
}

/// Ownership detached from `BackendState` so the blocking stop/wait/audio-drain
/// work can run without holding `BackendManager.state`.
struct ManagedBackendTermination {
    child: Option<Child>,
    job: Option<BackendJob>,
    access: BackendAccess,
}

type BackendTerminator = Arc<dyn Fn(ManagedBackendTermination) + Send + Sync>;

#[cfg(windows)]
struct BackendJob {
    handle: HANDLE,
}

#[cfg(windows)]
unsafe impl Send for BackendJob {}

#[cfg(windows)]
impl Drop for BackendJob {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                let _ = CloseHandle(self.handle);
            }
        }
    }
}

#[cfg(not(windows))]
struct BackendJob;

#[cfg(windows)]
pub struct SingleInstanceGuard {
    handle: HANDLE,
    show_event: HANDLE,
    started_at_ms: u128,
}

#[cfg(windows)]
unsafe impl Send for SingleInstanceGuard {}

#[cfg(windows)]
unsafe impl Sync for SingleInstanceGuard {}

#[cfg(windows)]
impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                let _ = ReleaseMutex(self.handle);
                let _ = CloseHandle(self.handle);
            }
            if !self.show_event.is_null() {
                let _ = CloseHandle(self.show_event);
            }
        }
    }
}

#[cfg(not(windows))]
pub struct SingleInstanceGuard;

struct NativeDeviceEventsState {
    /// Dropping the handle stops the monitor, so it lives as long as the app.
    _handle: Mutex<Option<audio_devices::NativeDeviceEventMonitorHandle>>,
}

impl NativeDeviceEventsState {
    fn new(handle: Option<audio_devices::NativeDeviceEventMonitorHandle>) -> Self {
        Self {
            _handle: Mutex::new(handle),
        }
    }
}

struct ShellIpcState {
    config: shell_ipc::ShellIpcConfig,
    handle: Mutex<Option<shell_ipc::ShellIpcServerHandle>>,
}

impl ShellIpcState {
    fn new(
        config: shell_ipc::ShellIpcConfig,
        handle: Option<shell_ipc::ShellIpcServerHandle>,
    ) -> Self {
        Self {
            config,
            handle: Mutex::new(handle),
        }
    }

    fn config(&self) -> shell_ipc::ShellIpcConfig {
        self.config.clone()
    }

    fn is_running(&self) -> bool {
        lock_unpoisoned(&self.handle).is_some()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
struct PushToTalkIntent {
    gesture_id: String,
    revision: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct DesktopHotkeyAction {
    path: &'static str,
    push_to_talk: Option<PushToTalkIntent>,
}

impl DesktopHotkeyAction {
    fn request_body(&self, mut body: Option<Value>) -> Option<Value> {
        if let Some(intent) = &self.push_to_talk {
            let payload = body.get_or_insert_with(|| json!({}));
            payload["pushToTalk"] = json!(intent);
        }
        body
    }
}

impl NativeDeviceObserveOnlyLogState {
    fn maybe_summary(
        &mut self,
        event: &audio_devices::NativeDeviceEvent,
        now: Instant,
    ) -> Option<String> {
        self.observed_count = self.observed_count.saturating_add(1);
        let count_due = self.observed_count == 1
            || self
                .observed_count
                .is_multiple_of(NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS);
        let time_due = self
            .last_logged_at
            .map(|last| now.duration_since(last) >= NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL)
            .unwrap_or(true);
        if !count_due && !time_due {
            return None;
        }
        self.last_logged_at = Some(now);
        Some(format!(
            "native device events observed summary mode=observe-only count={} last_kind={} flow={} role={} endpoint_hash={}",
            self.observed_count, event.event_kind, event.flow, event.role, event.endpoint_id_hash
        ))
    }
}

#[cfg(windows)]
struct RegistryKey {
    handle: HKEY,
}

#[cfg(windows)]
impl Drop for RegistryKey {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                let _ = RegCloseKey(self.handle);
            }
        }
    }
}

/// Shared handle: the thread that starts Python before the desktop is built and
/// the Tauri-managed state own the same backend. The last handle stops it.
#[derive(Clone)]
pub struct BackendManager(Arc<BackendManagerInner>);

impl BackendManager {
    /// Backend access for a background thread that must not keep Python alive.
    fn weak_access(&self) -> impl Fn() -> Option<BackendAccess> + Send + 'static {
        let manager = Arc::downgrade(&self.0);
        move || manager.upgrade().map(|manager| manager.access())
    }
}

impl std::ops::Deref for BackendManager {
    type Target = BackendManagerInner;

    fn deref(&self) -> &Self::Target {
        &self.0
    }
}

pub struct BackendManagerInner {
    state: Mutex<BackendState>,
    /// Blocking stop/wait/audio-drain phase. Production uses
    /// `terminate_managed_child`; tests inject a gated seam.
    terminator: BackendTerminator,
}

/// Clears `BackendState.terminating` exactly once. `finish` does it while
/// keeping the lock for the caller's follow-up decision (for example the
/// replacement spawn), so no other caller can observe an idle, childless state
/// and spawn a duplicate backend in between. If the blocking phase panics or
/// returns early, `Drop` performs the same cleanup so `terminating` can never
/// remain stuck.
struct BackendTerminationGuard<'a> {
    manager: &'a BackendManagerInner,
    generation: u64,
    armed: bool,
}

impl<'a> BackendTerminationGuard<'a> {
    fn finish(mut self) -> MutexGuard<'a, BackendState> {
        self.armed = false;
        let mut state = lock_unpoisoned(&self.manager.state);
        finish_managed_termination(&mut state, self.generation);
        state
    }
}

impl Drop for BackendTerminationGuard<'_> {
    fn drop(&mut self) {
        if self.armed {
            let mut state = lock_unpoisoned(&self.manager.state);
            finish_managed_termination(&mut state, self.generation);
        }
    }
}

impl BackendManager {
    fn new(shell_ipc_config: Option<shell_ipc::ShellIpcConfig>) -> Self {
        Self::with_terminator(shell_ipc_config, Arc::new(terminate_managed_child))
    }

    fn with_terminator(
        shell_ipc_config: Option<shell_ipc::ShellIpcConfig>,
        terminator: BackendTerminator,
    ) -> Self {
        Self(Arc::new(BackendManagerInner {
            terminator,
            state: Mutex::new(BackendState {
                base_url: base_url(DEFAULT_PORT),
                port: DEFAULT_PORT,
                child: None,
                job: None,
                started_at: None,
                unhealthy_since: None,
                last_ready_at: None,
                message: "Backend is waiting for desktop setup".to_string(),
                launch_kind: "none".to_string(),
                launch_config: None,
                session_token: resolve_session_token(),
                shell_ipc_config,
                terminating: None,
                termination_generation: 0,
            }),
        }))
    }
}

impl BackendManagerInner {
    /// Detaches the managed child under the caller's lock, releases the lock
    /// for the blocking stop (graceful HTTP shutdown, child wait, kill path,
    /// and both audio-sidecar drains), then re-acquires it to finalize. The
    /// returned guard is held across finalization, so the caller decides the
    /// next step (normally the replacement spawn) atomically.
    ///
    /// Callers must have checked `state.terminating.is_none()` under the same
    /// lock; at most one termination runs at a time.
    fn stop_managed_child_outside_lock<'a>(
        &'a self,
        mut state: MutexGuard<'a, BackendState>,
        message: &str,
    ) -> MutexGuard<'a, BackendState> {
        let (termination, generation) = begin_managed_termination(&mut state, message);
        let guard = BackendTerminationGuard {
            manager: self,
            generation,
            armed: true,
        };
        drop(state);
        (self.terminator)(termination);
        guard.finish()
    }

    fn configure_launch(
        &self,
        app_version: String,
        resource_dir: Option<PathBuf>,
    ) -> Result<(), &'static str> {
        let mut state = lock_unpoisoned(&self.state);
        if state.launch_config.is_some() {
            return Err("Backend launch is already configured");
        }
        state.launch_config = Some(BackendLaunchConfig {
            app_version,
            resource_dir,
        });
        state.message = "Backend not started".to_string();
        Ok(())
    }

    fn is_configured(&self) -> bool {
        lock_unpoisoned(&self.state).launch_config.is_some()
    }

    fn base_url(&self) -> String {
        lock_unpoisoned(&self.state).base_url.clone()
    }

    fn fast_ready_access(&self) -> Option<BackendAccess> {
        let mut state = lock_unpoisoned(&self.state);
        if state.launch_config.is_none()
            || state.terminating.is_some()
            || state.unhealthy_since.is_some()
            || state.last_ready_at.is_none()
        {
            return None;
        }
        refresh_child_state(&mut state);
        if state.child.is_none() && force_managed_backend() {
            state.last_ready_at = None;
            return None;
        }
        Some(BackendAccess {
            base_url: state.base_url.clone(),
            session_token: state.session_token.clone(),
            benchmark_activation_enabled: benchmark_activation_enabled(),
        })
    }

    fn access(&self) -> BackendAccess {
        let state = lock_unpoisoned(&self.state);
        BackendAccess {
            base_url: state.base_url.clone(),
            session_token: state.session_token.clone(),
            benchmark_activation_enabled: benchmark_activation_enabled(),
        }
    }

    fn ensure_started(&self) -> BackendStatus {
        // Phase 1: snapshot under lock, then release before the blocking health check.
        let (port, force_managed, child_pid, starting, access) = {
            let mut state = lock_unpoisoned(&self.state);
            if state.launch_config.is_none() {
                return status_from_state(&state, false);
            }
            if state.terminating.is_some() {
                // A replacement is already in flight; never probe the dying
                // process or spawn a second backend on the same port.
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            (
                state.port,
                force_managed_backend(),
                state.child.as_ref().map(Child::id),
                state.started_at.is_some(),
                BackendAccess {
                    base_url: state.base_url.clone(),
                    session_token: state.session_token.clone(),
                    benchmark_activation_enabled: benchmark_activation_enabled(),
                },
            )
        };

        // Phase 2: blocking probes outside the lock. A public health response alone
        // cannot prove that an existing process belongs to this shell instance: a
        // stale Scriber backend can occupy the default port with a different token.
        // Skip the TCP probe on cold start when we must spawn our own child or
        // nothing listens: Windows retries a refused loopback connection, so the
        // probe would only spend its whole timeout before Python can start.
        let health = if child_pid.is_none() && (force_managed || port_appears_free(port)) {
            false
        } else if starting {
            // Until Python listens, every attempt runs into this limit. Keep it
            // short so that readiness is noticed soon after it is reached.
            health_ready_within(port, STARTING_BACKEND_CONNECT_TIMEOUT)
        } else {
            health_ready(port)
        };
        let authenticated = if health && child_pid.is_none() && !force_managed {
            authenticated_backend_ready(&access)
        } else {
            true
        };
        let ready =
            backend_ready_for_snapshot(health, authenticated, child_pid.is_some(), force_managed);

        // Phase 3: relock and decide, guarding against port changes while unlocked.
        {
            let mut state = lock_unpoisoned(&self.state);
            if state.terminating.is_some() {
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            let current_child_pid = state.child.as_ref().map(Child::id);
            if ready
                && backend_snapshot_identity_matches(port, state.port, child_pid, current_child_pid)
            {
                state.started_at = None;
                state.unhealthy_since = None;
                state.last_ready_at = Some(Instant::now());
                state.message = if state.child.is_some() {
                    "Managed backend is ready".to_string()
                } else {
                    "Attached to existing backend".to_string()
                };
                return status_from_state(&state, true);
            }
            if state.child.is_some() {
                let now = Instant::now();
                if state.started_at.is_some() {
                    if managed_backend_start_timed_out(state.started_at, now) {
                        state = self.stop_managed_child_outside_lock(
                            state,
                            "Managed backend startup timed out; restarting",
                        );
                    } else {
                        state.message = "Managed backend is starting".to_string();
                        return status_from_state(&state, false);
                    }
                } else {
                    let unhealthy_since = *state.unhealthy_since.get_or_insert(now);
                    state.last_ready_at = None;
                    if managed_backend_unhealthy_timed_out(Some(unhealthy_since), now) {
                        write_shell_log("managed backend remained unhealthy; restarting");
                        state = self.stop_managed_child_outside_lock(
                            state,
                            "Managed backend remained unresponsive; restarting",
                        );
                    } else {
                        state.message =
                            "Managed backend is not responding; recovery pending".to_string();
                        return status_from_state(&state, false);
                    }
                }
            }

            let new_port = select_backend_port(state.port);
            start_managed_backend(&mut state, new_port, "Managed backend process started")
        }
    }

    fn status(&self) -> BackendStatus {
        // Phase 1: snapshot under lock.
        let (port, force_managed, child_pid, access) = {
            let mut state = lock_unpoisoned(&self.state);
            if state.launch_config.is_none() {
                return status_from_state(&state, false);
            }
            if state.terminating.is_some() {
                // The detached, still-exiting process may answer health with
                // this shell's token; it must not be mistaken for an external
                // backend.
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            (
                state.port,
                force_managed_backend(),
                state.child.as_ref().map(Child::id),
                BackendAccess {
                    base_url: state.base_url.clone(),
                    session_token: state.session_token.clone(),
                    benchmark_activation_enabled: benchmark_activation_enabled(),
                },
            )
        };

        // Phase 2: blocking probes outside the lock (up to a bounded local timeout).
        let health = health_ready(port);
        let authenticated = if health && child_pid.is_none() && !force_managed {
            authenticated_backend_ready(&access)
        } else {
            true
        };
        let snapshot_ready =
            backend_ready_for_snapshot(health, authenticated, child_pid.is_some(), force_managed);

        // Phase 3: relock and compute status.
        {
            let mut state = lock_unpoisoned(&self.state);
            if state.terminating.is_some() {
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            let ready = snapshot_ready
                && backend_snapshot_identity_matches(
                    port,
                    state.port,
                    child_pid,
                    state.child.as_ref().map(Child::id),
                );
            if ready {
                state.started_at = None;
                state.unhealthy_since = None;
                if state.child.is_none() {
                    state.message = "Attached to existing backend".to_string();
                }
            } else if !ready
                && state.child.is_some()
                && state.started_at.is_some()
                && managed_backend_start_timed_out(state.started_at, Instant::now())
            {
                state.message = "Managed backend startup timed out".to_string();
            } else if !ready && state.child.is_some() && state.started_at.is_none() {
                state.unhealthy_since.get_or_insert_with(Instant::now);
                state.message = "Managed backend is not responding; recovery pending".to_string();
            }
            status_from_state(&state, ready)
        }
    }

    fn restart(&self) -> Result<BackendStatus, String> {
        // Phase 1: snapshot under lock.
        let (port, access) = {
            let mut state = lock_unpoisoned(&self.state);
            if state.launch_config.is_none() {
                return Err(state.message.clone());
            }
            if state.terminating.is_some() {
                // Coalesce with the replacement already in flight.
                return Ok(status_from_state(&state, false));
            }
            refresh_child_state(&mut state);
            (
                state.port,
                BackendAccess {
                    base_url: state.base_url.clone(),
                    session_token: state.session_token.clone(),
                    benchmark_activation_enabled: benchmark_activation_enabled(),
                },
            )
        };

        // Phase 2: an external backend must answer with this shell's token. A
        // public health response from a stale process must not block recovery.
        let appears_external =
            !force_managed_backend() && health_ready(port) && authenticated_backend_ready(&access);

        // Phase 3: relock and act.
        let mut state = lock_unpoisoned(&self.state);
        if state.terminating.is_some() {
            return Ok(status_from_state(&state, false));
        }
        refresh_child_state(&mut state);
        // Guard: only reject if the port hasn't changed and we still have no managed child.
        if state.child.is_none() && appears_external && state.port == port {
            let message =
                "Cannot restart backend because the current backend is external".to_string();
            state.message = message.clone();
            return Err(message);
        }

        let mut state =
            self.stop_managed_child_outside_lock(state, "Managed backend is restarting");
        let new_port = select_backend_port(state.port);
        let status = start_managed_backend(&mut state, new_port, "Managed backend restarted");
        if status.managed {
            Ok(status)
        } else {
            Err(state.message.clone())
        }
    }
}
