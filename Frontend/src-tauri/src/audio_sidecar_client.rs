use crate::audio_codec::{EncoderImplementation, EncoderPlan};
use crate::shell_ipc::hash_sensitive_identifier;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::{
    env, fs,
    io::{self, BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, ExitStatus, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{self, Receiver, RecvTimeoutError},
        Mutex, MutexGuard, OnceLock,
    },
    thread,
    time::{Duration, Instant},
};
use uuid::Uuid;

#[cfg(windows)]
use std::os::windows::process::CommandExt;
#[cfg(windows)]
use windows_sys::Win32::{
    Foundation::{CloseHandle, INVALID_HANDLE_VALUE},
    System::{
        Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
            TH32CS_SNAPPROCESS,
        },
        Threading::{
            GetCurrentProcessId, OpenProcess, QueryFullProcessImageNameW, TerminateProcess,
            PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE,
        },
    },
};

const AUDIO_SIDECAR_EXE_ENV: &str = "SCRIBER_AUDIO_SIDECAR_EXE";
const AUDIO_SIDECAR_STANDBY_ENV: &str = "SCRIBER_AUDIO_SIDECAR_STANDBY";
const AUDIO_SIDECAR_PROTOCOL_VERSION: &str = "1";
const AUDIO_SIDECAR_NAME: &str = "scriber-audio-sidecar";
const AUDIO_STANDBY_REFILL_DELAY: Duration = Duration::from_millis(250);
const SIDECAR_RESPONSE_TIMEOUT: Duration = Duration::from_secs(5);
const SIDECAR_STATUS_RESPONSE_TIMEOUT: Duration = Duration::from_millis(1_500);
const SIDECAR_SHUTDOWN_TIMEOUT: Duration = Duration::from_millis(1_500);
const SIDECAR_SHUTDOWN_POLL_INTERVAL: Duration = Duration::from_millis(2);
const SIDECAR_JSON_LINE_MAX_BYTES: usize = 1024 * 1024;
const CAPTURE_STOP_RESULT_CACHE_TTL: Duration = Duration::from_secs(30);
const CAPTURE_STOP_RESULT_CACHE_MAX_ENTRIES: usize = 8;
const PREWARM_STOP_RESULT_CACHE_MAX_ENTRIES: usize = 8;
static AUDIO_LIFECYCLE_EPOCH: AtomicU64 = AtomicU64::new(0);
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

struct StandbyAudioSidecar {
    program: PathBuf,
    sidecar: ActiveAudioSidecar,
}

struct StandbyAudioSidecarSlot {
    entry: Mutex<Option<StandbyAudioSidecar>>,
    /// Held from the last admission check until a spawned worker is stored or
    /// stopped. Taken before `entry`, never after it.
    spawning: Mutex<()>,
    suspended: AtomicBool,
    refill_in_flight: AtomicBool,
}

struct StandbyRefillGuard {
    slot: &'static StandbyAudioSidecarSlot,
}

impl Drop for StandbyRefillGuard {
    fn drop(&mut self) {
        self.slot.refill_in_flight.store(false, Ordering::Release);
    }
}

impl StandbyAudioSidecarSlot {
    fn new() -> Self {
        Self {
            entry: Mutex::new(None),
            spawning: Mutex::new(()),
            suspended: AtomicBool::new(false),
            refill_in_flight: AtomicBool::new(false),
        }
    }

    fn lock_entry(&self) -> MutexGuard<'_, Option<StandbyAudioSidecar>> {
        self.entry
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn lock_spawning(&self) -> MutexGuard<'_, ()> {
        self.spawning
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn refill_allowed(&self, current_epoch: u64) -> bool {
        audio_sidecar_standby_enabled()
            && !self.suspended.load(Ordering::Acquire)
            && current_epoch.is_multiple_of(2)
    }

    fn store_if_current(
        &self,
        program: &Path,
        mut sidecar: ActiveAudioSidecar,
        spawn_epoch: u64,
        current_epoch: impl FnOnce() -> u64,
    ) -> bool {
        let mut slot = self.lock_entry();
        // A drain advances the epoch before it empties the slot under this
        // lock. Read here, the epoch cannot be older than the slot.
        let current_epoch = current_epoch();
        let still_valid =
            current_epoch == spawn_epoch && self.refill_allowed(current_epoch) && slot.is_none();
        if still_valid {
            *slot = Some(StandbyAudioSidecar {
                program: program.to_path_buf(),
                sidecar,
            });
            true
        } else {
            drop(slot);
            stop_standby_sidecar_process(&mut sidecar, "standbySpawnDiscarded");
            false
        }
    }

    fn take(&self, program: &Path) -> Option<ActiveAudioSidecar> {
        if !audio_sidecar_standby_enabled() {
            return None;
        }
        let mut standby = self.lock_entry().take()?;
        if standby.program != program {
            stop_standby_sidecar_process(&mut standby.sidecar, "standbyExecutableChanged");
            return None;
        }
        match standby.sidecar.child.try_wait() {
            Ok(None) => {
                standby.sidecar.started_at = Instant::now();
                Some(standby.sidecar)
            }
            Ok(Some(_)) => None,
            Err(_) => {
                let _ = standby.sidecar.child.kill();
                let _ = standby.sidecar.child.wait();
                None
            }
        }
    }

    fn suspend(&self, reason: &str) -> usize {
        self.suspended.store(true, Ordering::Release);
        // The updater replaces the program file. Also wait for a worker that is
        // just being launched: its thread sees the flag and stops it.
        let _spawning = self.lock_spawning();
        let standby = self.lock_entry().take();
        if let Some(mut standby) = standby {
            stop_standby_sidecar_process(&mut standby.sidecar, reason);
            1
        } else {
            0
        }
    }

    fn resume(&self) {
        self.suspended.store(false, Ordering::Release);
    }

    fn drain_for_shutdown(&self, reason: &str) -> usize {
        if is_terminal_shutdown_reason(reason) {
            self.suspended.store(true, Ordering::Release);
        }
        let standby = self.lock_entry().take();
        if let Some(mut standby) = standby {
            stop_standby_sidecar_process(&mut standby.sidecar, reason);
            1
        } else {
            0
        }
    }
}

struct ActiveAudioSidecar {
    child: Child,
    stdin: ChildStdin,
    response_rx: Receiver<SidecarOutput>,
    path_hash: Option<String>,
    pid: u32,
    started_at: Instant,
    capture_artifact_lease: Option<CaptureArtifactLease>,
    prewarm_stop_pending: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct CaptureArtifactLease {
    lease_id: String,
    path: PathBuf,
    plan: EncoderPlan,
}

#[derive(Debug, Clone)]
struct CachedCaptureStopResult {
    completed_at: Instant,
    result: AudioSidecarCallResult,
}

enum SidecarOutput {
    Line(String),
    Eof,
    ReadError(String),
}

#[derive(Debug, Clone)]
struct SidecarExitInfo {
    status: Option<ExitStatus>,
    killed_after_timeout: bool,
    wait_error: Option<String>,
}

#[derive(Debug, Clone)]
pub struct AudioSidecarCallResult {
    pub success: bool,
    pub error_code: Option<String>,
    pub fallback_reason: Option<String>,
    pub payload: Value,
    pub executable_available: bool,
    pub executable_path_hash: Option<String>,
    pub pid: Option<u32>,
}

pub fn audio_sidecar_executable_available() -> bool {
    find_audio_sidecar_executable().is_some()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AudioLifecycleDomain {
    Microphone,
    Meeting,
}

fn audio_lifecycle_domain(command: &str) -> Option<AudioLifecycleDomain> {
    match command {
        "captureStart" | "captureStop" | "prewarmStart" | "prewarmStop" | "prewarmStatus" => {
            Some(AudioLifecycleDomain::Microphone)
        }
        "meetingCaptureStart" | "meetingCaptureStop" => Some(AudioLifecycleDomain::Meeting),
        _ => None,
    }
}

fn audio_lifecycle_start_command(command: &str) -> bool {
    matches!(
        command,
        "captureStart" | "prewarmStart" | "meetingCaptureStart"
    )
}

fn lifecycle_start_epoch_is_current(accepted_epoch: Option<u64>, current_epoch: u64) -> bool {
    accepted_epoch.is_none_or(|accepted_epoch| {
        accepted_epoch == current_epoch && current_epoch.is_multiple_of(2)
    })
}

struct AudioLifecycleShutdownEpochGuard;

impl AudioLifecycleShutdownEpochGuard {
    fn begin() -> Self {
        // Odd generations mean a global drain is in progress. Starts can read
        // the generation before taking their owner lane, but they may not
        // survive across either edge of the drain.
        AUDIO_LIFECYCLE_EPOCH.fetch_add(1, Ordering::AcqRel);
        Self
    }
}

impl Drop for AudioLifecycleShutdownEpochGuard {
    fn drop(&mut self) {
        // Return to an even, startable generation before the lifecycle lanes
        // are released. A start accepted during the drain therefore observes
        // an epoch mismatch once it acquires its lane.
        AUDIO_LIFECYCLE_EPOCH.fetch_add(1, Ordering::AcqRel);
    }
}

fn microphone_audio_lifecycle_lane() -> &'static Mutex<()> {
    static LANE: OnceLock<Mutex<()>> = OnceLock::new();
    LANE.get_or_init(|| Mutex::new(()))
}

fn meeting_audio_lifecycle_lane() -> &'static Mutex<()> {
    static LANE: OnceLock<Mutex<()>> = OnceLock::new();
    LANE.get_or_init(|| Mutex::new(()))
}

fn lock_audio_lifecycle_lane(domain: AudioLifecycleDomain) -> MutexGuard<'static, ()> {
    let lane = match domain {
        AudioLifecycleDomain::Microphone => microphone_audio_lifecycle_lane(),
        AudioLifecycleDomain::Meeting => meeting_audio_lifecycle_lane(),
    };
    lane.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

pub fn call_audio_sidecar_command(command: &str, payload: Value) -> AudioSidecarCallResult {
    with_audio_lifecycle_lane(command, || {
        call_audio_sidecar_command_unlocked(command, payload)
    })
}

fn with_audio_lifecycle_lane(
    command: &str,
    operation: impl FnOnce() -> AudioSidecarCallResult,
) -> AudioSidecarCallResult {
    // A start is accepted in the current lifecycle generation before it waits for its owner
    // lane. A concurrent global shutdown increments the generation while holding both lanes;
    // once this call acquires its lane, an old accepted start is rejected instead of recreating a
    // sidecar behind the shutdown drain.
    let accepted_epoch = audio_lifecycle_start_command(command)
        .then(|| AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire));
    // Meeting startup also creates a microphone producer. Match global drain
    // lock order so it cannot pass a pending-stop check before another lane
    // retires that prewarm. Meeting stop/status remain independent.
    let _microphone_guard = (command == "meetingCaptureStart")
        .then(|| lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone));
    let _lifecycle_guard = audio_lifecycle_domain(command).map(lock_audio_lifecycle_lane);
    let current_epoch = AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire);
    if !lifecycle_start_epoch_is_current(accepted_epoch, current_epoch) {
        return unavailable_result(
            "audioLifecycleStartInvalidated",
            "Audio lifecycle changed while capture start was waiting; retry the start",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "retryable": true,
                "command": command,
            }),
            None,
            None,
        );
    }
    run_after_prewarm_stop_check(command, operation)
}

fn run_after_prewarm_stop_check(
    command: &str,
    operation: impl FnOnce() -> AudioSidecarCallResult,
) -> AudioSidecarCallResult {
    if matches!(
        command,
        "captureStart" | "prewarmStart" | "meetingCaptureStart"
    ) {
        if let Some(result) = pending_prewarm_stop_rejection() {
            return result;
        }
    }
    operation()
}

fn call_audio_sidecar_command_unlocked(command: &str, payload: Value) -> AudioSidecarCallResult {
    match command {
        "captureStart" => return start_audio_sidecar_capture(payload),
        "captureStatus" => return status_audio_sidecar_capture(payload),
        "captureStop" => return stop_audio_sidecar_capture(payload),
        "captureArtifactRelease" => return release_capture_artifact(payload),
        "meetingCaptureStart" => return start_audio_sidecar_meeting_capture(payload),
        "meetingCaptureStatus" => return status_audio_sidecar_meeting_capture(payload),
        "meetingCaptureStop" => return stop_audio_sidecar_meeting_capture(payload),
        "prewarmStart" => return start_audio_sidecar_prewarm(payload),
        "prewarmStatus" => return status_audio_sidecar_prewarm(payload),
        "prewarmStop" => return stop_audio_sidecar_prewarm(payload),
        _ => {}
    }

    let Some(program) = find_audio_sidecar_executable() else {
        return unavailable_result(
            "audioCaptureUnavailable",
            "Rust audio sidecar executable was not found",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": false,
            }),
            None,
            None,
        );
    };
    call_audio_sidecar_command_once(&program, command, payload)
}

fn is_terminal_shutdown_reason(reason: &str) -> bool {
    matches!(
        reason,
        "shellExit"
            | "shellQuit"
            | "shellMenuSmokeQuit"
            | "shellRestartApp"
            | "desktopUpdateInstall"
    )
}

fn audio_sidecar_standby_enabled() -> bool {
    match env::var(AUDIO_SIDECAR_STANDBY_ENV) {
        Ok(raw) => !matches!(
            raw.trim().to_ascii_lowercase().as_str(),
            "0" | "false" | "no" | "off"
        ),
        Err(_) => true,
    }
}

fn standby_audio_sidecar_slot() -> &'static StandbyAudioSidecarSlot {
    static STANDBY: OnceLock<StandbyAudioSidecarSlot> = OnceLock::new();
    STANDBY.get_or_init(StandbyAudioSidecarSlot::new)
}

fn stop_standby_sidecar_process(sidecar: &mut ActiveAudioSidecar, reason: &str) {
    stop_sidecar_process("", sidecar, reason);
}

fn warm_standby_audio_sidecar_for(program: &Path) -> bool {
    let slot_state = standby_audio_sidecar_slot();
    let initial_epoch = AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire);
    if !slot_state.refill_allowed(initial_epoch) {
        return false;
    }
    let stale = {
        let mut slot = slot_state.lock_entry();
        if let Some(existing) = slot.as_mut() {
            if existing.program == program && matches!(existing.sidecar.child.try_wait(), Ok(None))
            {
                return true;
            }
            slot.take()
        } else {
            None
        }
    };
    if let Some(mut stale) = stale {
        stop_standby_sidecar_process(&mut stale.sidecar, "standbyReplaced");
    }
    let _spawning = slot_state.lock_spawning();
    let spawn_epoch = AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire);
    if !slot_state.refill_allowed(spawn_epoch) {
        return false;
    }
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let Ok(sidecar) = spawn_audio_sidecar_process(program, path_hash) else {
        return false;
    };
    slot_state.store_if_current(program, sidecar, spawn_epoch, || {
        AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire)
    })
}

fn schedule_standby_audio_sidecar_refill(delay: Duration) {
    let slot_state = standby_audio_sidecar_slot();
    if !slot_state.refill_allowed(AUDIO_LIFECYCLE_EPOCH.load(Ordering::Acquire)) {
        return;
    }
    if slot_state.lock_entry().is_some() {
        return;
    }
    let Some(program) = find_audio_sidecar_executable() else {
        return;
    };
    if slot_state
        .refill_in_flight
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    let spawned = thread::Builder::new()
        .name("scriber-audio-sidecar-standby".to_string())
        .spawn(move || {
            let _guard = StandbyRefillGuard { slot: slot_state };
            if !delay.is_zero() {
                thread::sleep(delay);
            }
            let _ = warm_standby_audio_sidecar_for(&program);
        });
    if spawned.is_err() {
        slot_state.refill_in_flight.store(false, Ordering::Release);
    }
}

pub fn warm_standby_audio_sidecar_async() {
    schedule_standby_audio_sidecar_refill(Duration::ZERO);
}

pub fn suspend_standby_audio_sidecar(reason: &str) -> usize {
    standby_audio_sidecar_slot().suspend(reason)
}

pub fn resume_standby_audio_sidecar() {
    standby_audio_sidecar_slot().resume();
    schedule_standby_audio_sidecar_refill(Duration::ZERO);
}

fn take_or_spawn_audio_sidecar(
    program: &Path,
    path_hash: Option<String>,
) -> Result<(ActiveAudioSidecar, bool), AudioSidecarCallResult> {
    if let Some(mut sidecar) = standby_audio_sidecar_slot().take(program) {
        sidecar.path_hash = path_hash;
        return Ok((sidecar, true));
    }
    spawn_audio_sidecar_process(program, path_hash).map(|sidecar| (sidecar, false))
}

fn standby_failure_allows_fresh_retry(result: &AudioSidecarCallResult) -> bool {
    matches!(
        result.error_code.as_deref(),
        Some("audioSidecarWriteFailed" | "audioSidecarEmptyResponse")
    )
}

pub fn shutdown_all_audio_sidecars(reason: &str) -> usize {
    // Keep shutdown ordered with every owner mutation. The fixed Microphone -> Meeting order is
    // also used by all future multi-domain work to prevent lock inversion.
    let _microphone_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Microphone);
    let _meeting_guard = lock_audio_lifecycle_lane(AudioLifecycleDomain::Meeting);
    let _shutdown_epoch_guard = AudioLifecycleShutdownEpochGuard::begin();
    let mut sessions = lock_active_audio_sidecars();
    let entries: Vec<(String, ActiveAudioSidecar)> = sessions.drain().collect();
    drop(sessions);
    let mut prewarm_sessions = lock_active_audio_prewarm_sidecars();
    let prewarm_entries: Vec<(String, ActiveAudioSidecar)> = prewarm_sessions.drain().collect();
    drop(prewarm_sessions);
    let mut meeting_sessions = lock_active_audio_meeting_sidecars();
    let meeting_entries: Vec<(String, ActiveAudioSidecar)> = meeting_sessions.drain().collect();
    drop(meeting_sessions);

    let mut stopped = 0usize;
    for (stream_id, mut sidecar) in entries {
        stop_sidecar_process(&stream_id, &mut sidecar, reason);
        stopped = stopped.saturating_add(1);
    }
    for (prewarm_id, mut sidecar) in prewarm_entries {
        stop_prewarm_sidecar_process(&prewarm_id, &mut sidecar, reason);
        stopped = stopped.saturating_add(1);
    }
    for (meeting_capture_id, mut sidecar) in meeting_entries {
        stop_meeting_sidecar_process(&meeting_capture_id, &mut sidecar, reason);
        stopped = stopped.saturating_add(1);
    }
    stopped = stopped.saturating_add(standby_audio_sidecar_slot().drain_for_shutdown(reason));
    cleanup_all_capture_artifacts();
    stopped
}

pub fn cleanup_stray_audio_sidecar_processes(reason: &str) -> usize {
    cleanup_stray_audio_sidecar_processes_for(find_audio_sidecar_executable().as_deref(), reason)
}

fn active_audio_sidecars() -> &'static Mutex<HashMap<String, ActiveAudioSidecar>> {
    static ACTIVE_AUDIO_SIDECARS: OnceLock<Mutex<HashMap<String, ActiveAudioSidecar>>> =
        OnceLock::new();
    ACTIVE_AUDIO_SIDECARS.get_or_init(|| Mutex::new(HashMap::new()))
}

fn capture_stop_result_cache() -> &'static Mutex<HashMap<String, CachedCaptureStopResult>> {
    static CACHE: OnceLock<Mutex<HashMap<String, CachedCaptureStopResult>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn capture_artifact_leases() -> &'static Mutex<HashMap<String, CaptureArtifactLease>> {
    static LEASES: OnceLock<Mutex<HashMap<String, CaptureArtifactLease>>> = OnceLock::new();
    LEASES.get_or_init(|| Mutex::new(HashMap::new()))
}

fn capture_artifact_root() -> &'static PathBuf {
    static ROOT: OnceLock<PathBuf> = OnceLock::new();
    ROOT.get_or_init(|| {
        env::temp_dir().join(format!(
            "scriber-audio-artifacts-{}-{}",
            std::process::id(),
            Uuid::new_v4().simple()
        ))
    })
}

fn cached_capture_stop_result(stream_id: &str) -> Option<AudioSidecarCallResult> {
    let mut cache = capture_stop_result_cache()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    cache.retain(|_, entry| entry.completed_at.elapsed() <= CAPTURE_STOP_RESULT_CACHE_TTL);
    cache.get(stream_id).map(|entry| entry.result.clone())
}

fn cache_capture_stop_result(stream_id: &str, result: &AudioSidecarCallResult) {
    let mut cache = capture_stop_result_cache()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    cache.retain(|_, entry| entry.completed_at.elapsed() <= CAPTURE_STOP_RESULT_CACHE_TTL);
    if cache.len() >= CAPTURE_STOP_RESULT_CACHE_MAX_ENTRIES {
        if let Some(oldest) = cache
            .iter()
            .min_by_key(|(_, entry)| entry.completed_at)
            .map(|(stream_id, _)| stream_id.clone())
        {
            cache.remove(&oldest);
        }
    }
    cache.insert(
        stream_id.to_string(),
        CachedCaptureStopResult {
            completed_at: Instant::now(),
            result: result.clone(),
        },
    );
}

fn active_audio_prewarm_sidecars() -> &'static Mutex<HashMap<String, ActiveAudioSidecar>> {
    static ACTIVE_AUDIO_PREWARM_SIDECARS: OnceLock<Mutex<HashMap<String, ActiveAudioSidecar>>> =
        OnceLock::new();
    ACTIVE_AUDIO_PREWARM_SIDECARS.get_or_init(|| Mutex::new(HashMap::new()))
}

fn prewarm_stop_result_cache() -> &'static Mutex<HashMap<String, CachedCaptureStopResult>> {
    static CACHE: OnceLock<Mutex<HashMap<String, CachedCaptureStopResult>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn cached_prewarm_stop_result(prewarm_id: &str) -> Option<AudioSidecarCallResult> {
    prewarm_stop_result_cache()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .get(prewarm_id)
        .map(|entry| entry.result.clone())
}

fn cache_prewarm_stop_result(prewarm_id: &str, result: &AudioSidecarCallResult) {
    // A timeout can discard the Python response while this owner lane is still
    // joining the worker. Keep the eventual proof for a later retry, including
    // one delayed by a recording or device refresh. The cache is size-bounded,
    // not time-bounded; a pending owner cannot create replacement prewarms.
    if result.payload.get("processExited").and_then(Value::as_bool) != Some(true) {
        return;
    }
    let mut cache = prewarm_stop_result_cache()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if !cache.contains_key(prewarm_id) && cache.len() >= PREWARM_STOP_RESULT_CACHE_MAX_ENTRIES {
        if let Some(oldest) = cache
            .iter()
            .min_by_key(|(_, entry)| entry.completed_at)
            .map(|(id, _)| id.clone())
        {
            cache.remove(&oldest);
        }
    }
    cache.insert(
        prewarm_id.to_string(),
        CachedCaptureStopResult {
            completed_at: Instant::now(),
            result: result.clone(),
        },
    );
}

fn pending_prewarm_stop_rejection() -> Option<AudioSidecarCallResult> {
    let sessions = lock_active_audio_prewarm_sidecars();
    let sidecar = sessions
        .values()
        .find(|sidecar| sidecar.prewarm_stop_pending)?;
    Some(unavailable_result(
        "audioPrewarmStopPending",
        "The previous microphone producer has not confirmed process exit",
        json!({"sidecar": AUDIO_SIDECAR_NAME, "retryable": true}),
        sidecar.path_hash.clone(),
        Some(sidecar.pid),
    ))
}

fn active_audio_meeting_sidecars() -> &'static Mutex<HashMap<String, ActiveAudioSidecar>> {
    static ACTIVE_AUDIO_MEETING_SIDECARS: OnceLock<Mutex<HashMap<String, ActiveAudioSidecar>>> =
        OnceLock::new();
    ACTIVE_AUDIO_MEETING_SIDECARS.get_or_init(|| Mutex::new(HashMap::new()))
}

fn lock_active_audio_sidecars() -> MutexGuard<'static, HashMap<String, ActiveAudioSidecar>> {
    active_audio_sidecars()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn lock_active_audio_prewarm_sidecars() -> MutexGuard<'static, HashMap<String, ActiveAudioSidecar>>
{
    active_audio_prewarm_sidecars()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn lock_active_audio_meeting_sidecars() -> MutexGuard<'static, HashMap<String, ActiveAudioSidecar>>
{
    active_audio_meeting_sidecars()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn payload_prewarm_id(payload: &Value) -> String {
    payload
        .get("prewarmId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect()
}

fn drain_active_capture_sidecars(reason: &str) -> usize {
    let entries: Vec<(String, ActiveAudioSidecar)> = {
        let mut sessions = lock_active_audio_sidecars();
        sessions.drain().collect()
    };
    let stopped = entries.len();
    for (stream_id, mut sidecar) in entries {
        stop_sidecar_process(&stream_id, &mut sidecar, reason);
    }
    stopped
}

fn prepare_capture_artifact_lease(
    payload: &mut Value,
) -> Result<Option<CaptureArtifactLease>, String> {
    let capture_sample_rate: u32 = payload
        .get("sampleRate")
        .and_then(Value::as_u64)
        .and_then(|value| value.try_into().ok())
        .unwrap_or(16_000);
    let capture_channels: u16 = payload
        .get("channels")
        .and_then(Value::as_u64)
        .and_then(|value| value.try_into().ok())
        .unwrap_or(1);
    {
        let Some(object) = payload.as_object_mut() else {
            return Err("capture payload must be an object".to_string());
        };
        // The lease is an internal shell-to-sidecar capability. Never trust or
        // forward a caller-supplied path across this boundary.
        object.remove("artifactLease");
    }
    let plan = EncoderPlan::parse_optional(payload, capture_sample_rate, capture_channels)
        .map_err(|error| error.code().to_string())?;
    let Some(plan) = plan else {
        return Ok(None);
    };
    if plan.implementation != EncoderImplementation::WavPcm16FileV1 {
        return Ok(None);
    }

    let root = capture_artifact_root();
    fs::create_dir_all(root)
        .map_err(|error| format!("capture artifact directory creation failed: {error}"))?;
    let lease_id = Uuid::new_v4().simple().to_string();
    let path = root.join(format!("{lease_id}.wav"));
    if path.exists() {
        return Err("capture artifact lease path already exists".to_string());
    }
    payload
        .as_object_mut()
        .expect("capture payload was validated as an object")
        .insert(
            "artifactLease".to_string(),
            json!({
                "schemaVersion": "1",
                "leaseId": lease_id,
                "path": path,
            }),
        );
    Ok(Some(CaptureArtifactLease {
        lease_id,
        path,
        plan,
    }))
}

fn capture_artifact_path_is_owned(path: &Path) -> bool {
    path.parent() == Some(capture_artifact_root().as_path())
        && path
            .file_name()
            .and_then(|value| value.to_str())
            .is_some_and(|name| {
                name.len() == 36
                    && name.ends_with(".wav")
                    && name[..32].bytes().all(|byte| byte.is_ascii_hexdigit())
            })
}

fn cleanup_capture_artifact_lease(lease: CaptureArtifactLease) -> bool {
    if !capture_artifact_path_is_owned(&lease.path) {
        return false;
    }
    for attempt in 0..3 {
        match fs::remove_file(&lease.path) {
            Ok(()) => return true,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return true,
            Err(_) if attempt < 2 => thread::sleep(Duration::from_millis(10)),
            Err(_) => return false,
        }
    }
    false
}

fn cleanup_or_retain_capture_artifact_lease(lease: CaptureArtifactLease) -> bool {
    if cleanup_capture_artifact_lease(lease.clone()) {
        return true;
    }
    capture_artifact_leases()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .insert(lease.lease_id.clone(), lease);
    false
}

fn cleanup_all_capture_artifacts() {
    let leases: Vec<CaptureArtifactLease> = capture_artifact_leases()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .drain()
        .map(|(_, lease)| lease)
        .collect();
    let mut cleanup_failed = Vec::new();
    for lease in leases {
        if !cleanup_capture_artifact_lease(lease.clone()) {
            cleanup_failed.push(lease);
        }
    }
    if !cleanup_failed.is_empty() {
        let mut registry = capture_artifact_leases()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        for lease in cleanup_failed {
            registry.insert(lease.lease_id.clone(), lease);
        }
    }
    let root = capture_artifact_root();
    if capture_artifact_leases()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .is_empty()
        && root.parent() == Some(env::temp_dir().as_path())
    {
        let _ = fs::remove_dir(root);
    }
}

fn start_audio_sidecar_capture(payload: Value) -> AudioSidecarCallResult {
    // Microphone capture has exactly one owner. Reconcile any capture whose
    // previous Python stop timed out before starting or adopting a replacement.
    // The owner lifecycle lane is held by the public dispatcher while this runs.
    drain_active_capture_sidecars("captureStartReplacedActiveCapture");
    let prewarm_id = payload_prewarm_id(&payload);
    if !prewarm_id.is_empty() {
        let mut prewarm_sessions = lock_active_audio_prewarm_sidecars();
        if let Some(sidecar) = prewarm_sessions.remove(&prewarm_id) {
            drop(prewarm_sessions);
            return start_audio_sidecar_capture_with_sidecar(sidecar, payload);
        }
        drop(prewarm_sessions);
        let executable_available = audio_sidecar_executable_available();
        return unavailable_result(
            "audioCaptureUnavailable",
            "Rust audio prewarm session was not found for capture adoption",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": executable_available,
                "prewarmAdoptionRequested": true,
            }),
            None,
            None,
        );
    }

    let Some(program) = find_audio_sidecar_executable() else {
        return unavailable_result(
            "audioCaptureUnavailable",
            "Rust audio sidecar executable was not found",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": false,
            }),
            None,
            None,
        );
    };
    start_audio_sidecar_capture_at(&program, payload)
}

fn start_audio_sidecar_capture_at(program: &Path, payload: Value) -> AudioSidecarCallResult {
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let (sidecar, from_standby) = match take_or_spawn_audio_sidecar(program, path_hash.clone()) {
        Ok(result) => result,
        Err(result) => return result,
    };
    let retry_payload = from_standby.then(|| payload.clone());
    let mut response = start_audio_sidecar_capture_with_sidecar(sidecar, payload);
    if from_standby && !response.success && standby_failure_allows_fresh_retry(&response) {
        if let Some(fresh_payload) = retry_payload {
            if let Ok(fresh_sidecar) = spawn_audio_sidecar_process(program, path_hash) {
                response = start_audio_sidecar_capture_with_sidecar(fresh_sidecar, fresh_payload);
            }
        }
    }
    if response.success {
        schedule_standby_audio_sidecar_refill(AUDIO_STANDBY_REFILL_DELAY);
    }
    response
}

fn start_audio_sidecar_capture_with_sidecar(
    mut sidecar: ActiveAudioSidecar,
    mut payload: Value,
) -> AudioSidecarCallResult {
    match prepare_capture_artifact_lease(&mut payload) {
        Ok(lease) => sidecar.capture_artifact_lease = lease,
        Err(error) => {
            stop_sidecar_process("", &mut sidecar, "captureArtifactLeaseCreateFailed");
            return unavailable_result(
                "audioCaptureArtifactLeaseCreateFailed",
                error,
                json!({
                    "sidecar": AUDIO_SIDECAR_NAME,
                    "captureAvailable": false,
                }),
                sidecar.path_hash.clone(),
                Some(sidecar.pid),
            );
        }
    }
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, "captureStart", payload);
    let path_hash = sidecar.path_hash.clone();

    if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        if let Some(lease) = sidecar.capture_artifact_lease.take() {
            let _ = cleanup_or_retain_capture_artifact_lease(lease);
        }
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
        Err(result) => {
            let _ = sidecar.child.kill();
            let _ = sidecar.child.wait();
            if let Some(lease) = sidecar.capture_artifact_lease.take() {
                let _ = cleanup_or_retain_capture_artifact_lease(lease);
            }
            return with_process_identity(result, path_hash, Some(sidecar.pid));
        }
    };

    if !response.success {
        stop_sidecar_process("", &mut sidecar, "captureStartFailed");
        return response;
    }

    let stream_id = response
        .payload
        .get("streamId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .to_string();
    if stream_id.is_empty() {
        stop_sidecar_process("", &mut sidecar, "missingStreamId");
        return unavailable_result(
            "audioSidecarMissingStreamId",
            "Rust audio sidecar captureStart succeeded without streamId",
            response.payload,
            path_hash,
            Some(sidecar.pid),
        );
    }

    let replaced = {
        let mut sessions = lock_active_audio_sidecars();
        let replaced: Vec<(String, ActiveAudioSidecar)> = sessions.drain().collect();
        sessions.insert(stream_id.clone(), sidecar);
        replaced
    };
    for (old_stream_id, mut old_sidecar) in replaced {
        let reason = if old_stream_id == stream_id {
            "duplicateStreamId"
        } else {
            "captureStartReplacedActiveCapture"
        };
        stop_sidecar_process(&old_stream_id, &mut old_sidecar, reason);
    }
    response
}

fn start_audio_sidecar_meeting_capture(payload: Value) -> AudioSidecarCallResult {
    let Some(program) = find_audio_sidecar_executable() else {
        return unavailable_result(
            "meetingCaptureUnavailable",
            "Rust audio sidecar executable was not found",
            json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": false}),
            None,
            None,
        );
    };
    start_audio_sidecar_meeting_capture_at(&program, payload)
}

fn start_audio_sidecar_meeting_capture_at(
    program: &Path,
    payload: Value,
) -> AudioSidecarCallResult {
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let (sidecar, from_standby) = match take_or_spawn_audio_sidecar(program, path_hash.clone()) {
        Ok(result) => result,
        Err(result) => return result,
    };
    let retry_payload = from_standby.then(|| payload.clone());
    let mut response = start_audio_sidecar_meeting_capture_with_sidecar(sidecar, payload);
    if from_standby && !response.success && standby_failure_allows_fresh_retry(&response) {
        if let Some(fresh_payload) = retry_payload {
            if let Ok(fresh_sidecar) = spawn_audio_sidecar_process(program, path_hash) {
                response =
                    start_audio_sidecar_meeting_capture_with_sidecar(fresh_sidecar, fresh_payload);
            }
        }
    }
    if response.success {
        schedule_standby_audio_sidecar_refill(AUDIO_STANDBY_REFILL_DELAY);
    }
    response
}

fn start_audio_sidecar_meeting_capture_with_sidecar(
    mut sidecar: ActiveAudioSidecar,
    payload: Value,
) -> AudioSidecarCallResult {
    let path_hash = sidecar.path_hash.clone();
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, "meetingCaptureStart", payload);
    if let Err(error) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        return unavailable_result(
            "audioSidecarWriteFailed",
            error,
            json!({"sidecar": AUDIO_SIDECAR_NAME, "meetingCaptureAvailable": false}),
            path_hash,
            Some(sidecar.pid),
        );
    }
    let response = match read_sidecar_response_line(&sidecar.response_rx) {
        Ok(line) => {
            parse_sidecar_response(&line, &request_id, path_hash.clone(), Some(sidecar.pid))
        }
        Err(result) => {
            let _ = sidecar.child.kill();
            let _ = sidecar.child.wait();
            return with_process_identity(result, path_hash, Some(sidecar.pid));
        }
    };
    if !response.success {
        stop_meeting_sidecar_process("", &mut sidecar, "meetingCaptureStartFailed");
        return response;
    }
    let meeting_capture_id = response
        .payload
        .get("meetingCaptureId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .to_string();
    if meeting_capture_id.is_empty() {
        stop_meeting_sidecar_process("", &mut sidecar, "missingMeetingCaptureId");
        return unavailable_result(
            "audioSidecarMissingMeetingCaptureId",
            "Rust audio sidecar meetingCaptureStart succeeded without meetingCaptureId",
            response.payload,
            path_hash,
            Some(sidecar.pid),
        );
    }
    let replaced = {
        let mut sessions = lock_active_audio_meeting_sidecars();
        let replaced: Vec<(String, ActiveAudioSidecar)> = sessions.drain().collect();
        sessions.insert(meeting_capture_id.clone(), sidecar);
        replaced
    };
    for (old_id, mut old_sidecar) in replaced {
        stop_meeting_sidecar_process(&old_id, &mut old_sidecar, "meetingCaptureReplaced");
    }
    response
}

fn meeting_capture_id(payload: &Value) -> String {
    payload
        .get("meetingCaptureId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect()
}

fn status_audio_sidecar_meeting_capture(payload: Value) -> AudioSidecarCallResult {
    call_active_meeting_sidecar("meetingCaptureStatus", payload, false)
}

fn stop_audio_sidecar_meeting_capture(payload: Value) -> AudioSidecarCallResult {
    call_active_meeting_sidecar("meetingCaptureStop", payload, true)
}

fn call_active_meeting_sidecar(
    command: &str,
    payload: Value,
    remove: bool,
) -> AudioSidecarCallResult {
    let id = meeting_capture_id(&payload);
    if id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({"active": false, "meetingCaptureId": "", "reason": "missingMeetingCaptureId"}),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }
    let mut sessions = lock_active_audio_meeting_sidecars();
    if !sessions.contains_key(&id) {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({"active": false, "meetingCaptureId": id, "reason": "noActiveMeetingCapture"}),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, command, json!({"meetingCaptureId": id}));
    let response = {
        let sidecar = sessions.get_mut(&id).unwrap();
        let path_hash = sidecar.path_hash.clone();
        let pid = Some(sidecar.pid);
        if let Err(error) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
            unavailable_result(
                "audioSidecarWriteFailed",
                error,
                json!({"active": false, "meetingCaptureId": id}),
                path_hash,
                pid,
            )
        } else {
            match read_sidecar_response_line_with_timeout(
                &sidecar.response_rx,
                if remove {
                    SIDECAR_RESPONSE_TIMEOUT
                } else {
                    SIDECAR_STATUS_RESPONSE_TIMEOUT
                },
            ) {
                Ok(line) => parse_sidecar_response(&line, &request_id, path_hash, pid),
                Err(result) => result,
            }
        }
    };
    // A meeting status check is observational. Even when the relay has
    // finished, keep the process registered until meetingCaptureStop can join
    // its workers and return the redacted relay/writer diagnostics.
    if remove || !response.success {
        if let Some(mut sidecar) = sessions.remove(&id) {
            let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
            let _ = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
        }
    }
    response
}

fn start_audio_sidecar_prewarm(payload: Value) -> AudioSidecarCallResult {
    let Some(program) = find_audio_sidecar_executable() else {
        return unavailable_result(
            "audioPrewarmUnavailable",
            "Rust audio sidecar executable was not found",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": false,
            }),
            None,
            None,
        );
    };
    start_prewarm_then_reconcile_capture(
        || start_audio_sidecar_prewarm_at(&program, payload),
        drain_active_capture_sidecars,
    )
}

fn start_prewarm_then_reconcile_capture(
    start_prewarm: impl FnOnce() -> AudioSidecarCallResult,
    drain_capture: impl FnOnce(&str) -> usize,
) -> AudioSidecarCallResult {
    // Keep the active WASAPI client alive until the replacement idle prewarm
    // has opened the endpoint and reported ready. This overlap is what keeps
    // the Windows microphone privacy indicator continuously lit when an
    // always-on Live Mic session stops. A failed prewarm start deliberately
    // leaves capture untouched; Python can then stop it normally and retry the
    // prewarm after cleanup.
    let result = start_prewarm();
    if result.success {
        drain_capture("prewarmReadyReplacedActiveCapture");
    }
    result
}

fn start_audio_sidecar_prewarm_at(program: &Path, payload: Value) -> AudioSidecarCallResult {
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let (sidecar, from_standby) = match take_or_spawn_audio_sidecar(program, path_hash.clone()) {
        Ok(result) => result,
        Err(result) => return result,
    };
    let retry_payload = from_standby.then(|| payload.clone());
    let mut response = start_audio_sidecar_prewarm_with_sidecar(sidecar, payload);
    if from_standby && !response.success && standby_failure_allows_fresh_retry(&response) {
        if let Some(fresh_payload) = retry_payload {
            if let Ok(fresh_sidecar) = spawn_audio_sidecar_process(program, path_hash) {
                response = start_audio_sidecar_prewarm_with_sidecar(fresh_sidecar, fresh_payload);
            }
        }
    }
    if response.success {
        schedule_standby_audio_sidecar_refill(AUDIO_STANDBY_REFILL_DELAY);
    }
    response
}

fn start_audio_sidecar_prewarm_with_sidecar(
    mut sidecar: ActiveAudioSidecar,
    payload: Value,
) -> AudioSidecarCallResult {
    let path_hash = sidecar.path_hash.clone();
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, "prewarmStart", payload);

    if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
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
        Err(result) => {
            let _ = sidecar.child.kill();
            let _ = sidecar.child.wait();
            return with_process_identity(result, path_hash, Some(sidecar.pid));
        }
    };

    if !response.success {
        stop_prewarm_sidecar_process("", &mut sidecar, "prewarmStartFailed");
        return response;
    }

    let prewarm_id = response
        .payload
        .get("prewarmId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .to_string();
    if prewarm_id.is_empty() {
        stop_prewarm_sidecar_process("", &mut sidecar, "missingPrewarmId");
        return unavailable_result(
            "audioSidecarMissingPrewarmId",
            "Rust audio sidecar prewarmStart succeeded without prewarmId",
            response.payload,
            path_hash,
            Some(sidecar.pid),
        );
    }

    let replaced = {
        let mut sessions = lock_active_audio_prewarm_sidecars();
        let replaced: Vec<(String, ActiveAudioSidecar)> = sessions.drain().collect();
        sessions.insert(prewarm_id.clone(), sidecar);
        replaced
    };
    for (old_prewarm_id, mut old_sidecar) in replaced {
        let reason = if old_prewarm_id == prewarm_id {
            "duplicatePrewarmId"
        } else {
            "prewarmStartReplacedActivePrewarm"
        };
        stop_prewarm_sidecar_process(&old_prewarm_id, &mut old_sidecar, reason);
    }
    response
}

include!("audio_sidecar_client_capture.rs");
include!("audio_sidecar_client_process.rs");

#[cfg(test)]
mod tests {
    include!("tests/audio_sidecar_client_test.rs");
}
