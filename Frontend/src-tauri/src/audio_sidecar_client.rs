use crate::audio_codec::{EncoderImplementation, EncoderPlan};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::{
    env, fs,
    io::{self, BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, ExitStatus, Stdio},
    sync::{
        atomic::{AtomicU64, Ordering},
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
const AUDIO_SIDECAR_PROTOCOL_VERSION: &str = "1";
const AUDIO_SIDECAR_NAME: &str = "scriber-audio-sidecar";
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
    let sidecar = match spawn_audio_sidecar_process(program, path_hash) {
        Ok(sidecar) => sidecar,
        Err(result) => return result,
    };
    start_audio_sidecar_capture_with_sidecar(sidecar, payload)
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
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let mut sidecar = match spawn_audio_sidecar_process(&program, path_hash.clone()) {
        Ok(sidecar) => sidecar,
        Err(result) => return result,
    };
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
    let mut sidecar = match spawn_audio_sidecar_process(program, path_hash.clone()) {
        Ok(sidecar) => sidecar,
        Err(result) => return result,
    };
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

fn stop_audio_sidecar_capture(payload: Value) -> AudioSidecarCallResult {
    let artifact_handoff_requested = payload
        .get("artifactHandoff")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let demote_to_prewarm = payload
        .get("demoteToPrewarm")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let stream_id = payload
        .get("streamId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if stream_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "streamId": "",
                "reason": "missingStreamId",
            }),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_sidecars();
    let Some(mut sidecar) = sessions.remove(&stream_id) else {
        if let Some(result) = cached_capture_stop_result(&stream_id) {
            return result;
        }
        let executable_available = audio_sidecar_executable_available();
        let reason = if executable_available {
            "noActiveCapture"
        } else {
            "noRustAudioSidecar"
        };
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "streamId": stream_id,
                "reason": reason,
            }),
            executable_available,
            executable_path_hash: None,
            pid: None,
        };
    };
    drop(sessions);

    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(
        &request_id,
        "captureStop",
        json!({
            "streamId": stream_id,
            "demoteToPrewarm": demote_to_prewarm,
        }),
    );
    let path_hash = sidecar.path_hash.clone();
    let pid = Some(sidecar.pid);
    let artifact_lease = sidecar.capture_artifact_lease.take();
    if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        let result = unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
                "streamId": stream_id,
                "stopped": false,
            }),
            path_hash,
            pid,
        );
        if let Some(lease) = artifact_lease {
            let _ = cleanup_or_retain_capture_artifact_lease(lease);
        }
        cache_capture_stop_result(&stream_id, &result);
        return result;
    }

    let mut result = match read_sidecar_response_line(&sidecar.response_rx) {
        Ok(line) => parse_sidecar_response(&line, &request_id, path_hash.clone(), pid),
        Err(result) => with_process_identity(result, path_hash.clone(), pid),
    };
    let demoted_prewarm_id = if demote_to_prewarm
        && result.success
        && result
            .payload
            .get("demotedToPrewarm")
            .and_then(Value::as_bool)
            == Some(true)
    {
        result
            .payload
            .get("prewarmId")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|id| !id.is_empty() && id.len() <= 96)
            .map(str::to_string)
    } else {
        None
    };
    if let Some(new_prewarm_id) = demoted_prewarm_id {
        if let Some(object) = result.payload.as_object_mut() {
            object.insert(
                "sidecarUptimeMs".to_string(),
                json!(sidecar
                    .started_at
                    .elapsed()
                    .as_millis()
                    .min(u128::from(u64::MAX)) as u64),
            );
            object.insert("sidecarPid".to_string(), json!(sidecar.pid));
            object.insert("sidecarPathHash".to_string(), json!(path_hash));
        }
        let replaced = {
            let mut prewarms = lock_active_audio_prewarm_sidecars();
            let replaced: Vec<(String, ActiveAudioSidecar)> = prewarms.drain().collect();
            prewarms.insert(new_prewarm_id.clone(), sidecar);
            replaced
        };
        for (old_prewarm_id, mut old_sidecar) in replaced {
            stop_prewarm_sidecar_process(
                &old_prewarm_id,
                &mut old_sidecar,
                "demotedCaptureReplacedActivePrewarm",
            );
        }
        finalize_capture_artifact_handoff(&mut result, artifact_lease, artifact_handoff_requested);
        cache_capture_stop_result(&stream_id, &result);
        return result;
    }
    let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
    let exit = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    if let Some(object) = result.payload.as_object_mut() {
        object.insert(
            "sidecarUptimeMs".to_string(),
            json!(sidecar
                .started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u64::MAX)) as u64),
        );
        object.insert(
            "exitStatus".to_string(),
            json!(exit.status.as_ref().and_then(|value| value.code())),
        );
        insert_sidecar_exit_info_fields(object, &exit);
        object.insert("sidecarPid".to_string(), json!(sidecar.pid));
        object.insert("sidecarPathHash".to_string(), json!(path_hash));
    }
    finalize_capture_artifact_handoff(&mut result, artifact_lease, artifact_handoff_requested);
    cache_capture_stop_result(&stream_id, &result);
    result
}

fn validate_capture_artifact(
    result: &AudioSidecarCallResult,
    lease: &CaptureArtifactLease,
) -> Option<Value> {
    if !result.success || !capture_artifact_path_is_owned(&lease.path) {
        return None;
    }
    let preparation = result.payload.get("audioPreparation")?.as_object()?;
    if preparation.get("state").and_then(Value::as_str) != Some("ready")
        || preparation.get("artifactExposed").and_then(Value::as_bool) != Some(true)
    {
        return None;
    }
    let plan = preparation.get("plan")?;
    if plan != &lease.plan.to_payload() {
        return None;
    }
    let artifact = preparation.get("artifact")?.as_object()?;
    if artifact.get("schemaVersion").and_then(Value::as_str) != Some("1")
        || artifact.get("leaseId").and_then(Value::as_str) != Some(lease.lease_id.as_str())
        || artifact.get("path").and_then(Value::as_str)
            != Some(lease.path.to_string_lossy().as_ref())
        || artifact.get("format").and_then(Value::as_str) != Some("wav_pcm16")
        || artifact.get("contentType").and_then(Value::as_str) != Some("audio/wav")
        || artifact.get("owner").and_then(Value::as_str) != Some("tauriShellPendingHandoff")
        || artifact.get("cleanupCommand").and_then(Value::as_str)
            != Some("audioCaptureArtifactRelease")
    {
        return None;
    }
    let byte_length = artifact.get("byteLength")?.as_u64()?;
    let pcm_bytes = artifact.get("pcmBytes")?.as_u64()?;
    let sample_rate = artifact.get("sampleRate")?.as_u64()?;
    let channels = artifact.get("channels")?.as_u64()?;
    let bits_per_sample = artifact.get("bitsPerSample")?.as_u64()?;
    if byte_length != pcm_bytes.saturating_add(44) || byte_length > 64 * 1024 * 1024 + 44 {
        return None;
    }
    if !(8_000..=192_000).contains(&sample_rate)
        || !(1..=16).contains(&channels)
        || bits_per_sample != 16
    {
        return None;
    }
    if sample_rate != u64::from(lease.plan.sample_rate)
        || channels != u64::from(lease.plan.channels)
        || bits_per_sample != u64::from(lease.plan.bits_per_sample)
        || pcm_bytes > lease.plan.max_pcm_bytes
    {
        return None;
    }
    let block_align = channels.checked_mul(2)?;
    let byte_rate = sample_rate.checked_mul(block_align)?;
    if !pcm_bytes.is_multiple_of(block_align) {
        return None;
    }
    let mut file = fs::File::open(&lease.path).ok()?;
    let metadata = file.metadata().ok()?;
    if metadata.len() != byte_length {
        return None;
    }
    let mut header = [0_u8; 44];
    file.read_exact(&mut header).ok()?;
    if &header[0..4] != b"RIFF"
        || &header[8..12] != b"WAVE"
        || &header[12..16] != b"fmt "
        || u32::from_le_bytes(header[16..20].try_into().ok()?) != 16
        || u16::from_le_bytes(header[20..22].try_into().ok()?) != 1
        || u16::from_le_bytes(header[22..24].try_into().ok()?) as u64 != channels
        || u32::from_le_bytes(header[24..28].try_into().ok()?) as u64 != sample_rate
        || u32::from_le_bytes(header[28..32].try_into().ok()?) as u64 != byte_rate
        || u16::from_le_bytes(header[32..34].try_into().ok()?) as u64 != block_align
        || u16::from_le_bytes(header[34..36].try_into().ok()?) as u64 != bits_per_sample
        || &header[36..40] != b"data"
        || u32::from_le_bytes(header[4..8].try_into().ok()?) as u64 != pcm_bytes + 36
        || u32::from_le_bytes(header[40..44].try_into().ok()?) as u64 != pcm_bytes
    {
        return None;
    }
    Some(json!({
        "schemaVersion": "1",
        "leaseId": lease.lease_id,
        "path": lease.path,
        "format": "wav_pcm16",
        "contentType": "audio/wav",
        "byteLength": byte_length,
        "pcmBytes": pcm_bytes,
        "sampleRate": sample_rate,
        "channels": channels,
        "bitsPerSample": bits_per_sample,
        "owner": "pythonBackendLease",
        "cleanupCommand": "audioCaptureArtifactRelease",
    }))
}

fn finalize_capture_artifact_handoff(
    result: &mut AudioSidecarCallResult,
    lease: Option<CaptureArtifactLease>,
    handoff_requested: bool,
) {
    let Some(lease) = lease else {
        return;
    };
    let artifact = validate_capture_artifact(result, &lease);
    if handoff_requested {
        if let Some(artifact) = artifact {
            capture_artifact_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .insert(lease.lease_id.clone(), lease);
            if let Some(object) = result.payload.as_object_mut() {
                object.insert("captureArtifact".to_string(), artifact.clone());
                if let Some(preparation) = object
                    .get_mut("audioPreparation")
                    .and_then(Value::as_object_mut)
                {
                    preparation.insert("artifactExposed".to_string(), json!(true));
                    preparation.insert("artifact".to_string(), artifact);
                }
            }
            return;
        }
    }

    let _ = cleanup_or_retain_capture_artifact_lease(lease);
    if let Some(object) = result.payload.as_object_mut() {
        object.remove("captureArtifact");
        if let Some(preparation) = object
            .get_mut("audioPreparation")
            .and_then(Value::as_object_mut)
        {
            preparation.insert("artifactExposed".to_string(), json!(false));
            preparation.insert("artifact".to_string(), Value::Null);
            if handoff_requested {
                preparation.insert("state".to_string(), json!("invalidated"));
                preparation.insert(
                    "reason".to_string(),
                    json!("audioPreparationArtifactValidationFailed"),
                );
            }
        }
    }
}

fn release_capture_artifact(payload: Value) -> AudioSidecarCallResult {
    let lease_id = payload
        .get("leaseId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if lease_id.len() != 32 || !lease_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return unavailable_result(
            "audioCaptureArtifactLeaseInvalid",
            "capture artifact release requires a valid lease identifier",
            json!({"released": false}),
            None,
            None,
        );
    }
    let lease = capture_artifact_leases()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .remove(&lease_id);
    let (released, reason) = match lease {
        Some(lease) if cleanup_capture_artifact_lease(lease.clone()) => {
            (true, "audioCaptureArtifactReleased")
        }
        Some(lease) => {
            capture_artifact_leases()
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .insert(lease_id.clone(), lease);
            (false, "audioCaptureArtifactCleanupFailed")
        }
        None => (false, "audioCaptureArtifactAlreadyReleased"),
    };
    if released || reason == "audioCaptureArtifactAlreadyReleased" {
        capture_stop_result_cache()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .retain(|_, cached| {
                cached
                    .result
                    .payload
                    .get("captureArtifact")
                    .and_then(|value| value.get("leaseId"))
                    .and_then(Value::as_str)
                    != Some(lease_id.as_str())
            });
    }
    AudioSidecarCallResult {
        success: true,
        error_code: None,
        fallback_reason: None,
        payload: json!({
            "released": released,
            "reason": reason,
        }),
        executable_available: audio_sidecar_executable_available(),
        executable_path_hash: None,
        pid: None,
    }
}

fn status_audio_sidecar_capture(payload: Value) -> AudioSidecarCallResult {
    let stream_id = payload
        .get("streamId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if stream_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({"active": false, "streamId": "", "reason": "missingStreamId"}),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_sidecars();
    let Some(sidecar) = sessions.get_mut(&stream_id) else {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({"active": false, "streamId": stream_id, "reason": "noActiveCapture"}),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    };
    let path_hash = sidecar.path_hash.clone();
    let pid = Some(sidecar.pid);
    match sidecar.child.try_wait() {
        Ok(Some(status)) => {
            let _ = sessions.remove(&stream_id);
            return AudioSidecarCallResult {
                success: true,
                error_code: None,
                fallback_reason: None,
                payload: json!({
                    "active": false,
                    "streamId": stream_id,
                    "reason": "captureProcessExited",
                    "exitStatus": status.code(),
                }),
                executable_available: true,
                executable_path_hash: path_hash,
                pid,
            };
        }
        Err(err) => {
            return unavailable_result(
                "audioSidecarStatusFailed",
                format!("Rust audio capture status check failed: {err}"),
                json!({"active": false, "streamId": stream_id, "reason": "captureStatusFailed"}),
                path_hash,
                pid,
            );
        }
        Ok(None) => {}
    }

    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, "captureStatus", json!({"streamId": stream_id}));
    if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        let _ = sidecar.child.kill();
        let _ = sidecar.child.wait();
        let _ = sessions.remove(&stream_id);
        return unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({"active": false, "streamId": stream_id, "reason": "captureStatusWriteFailed"}),
            path_hash,
            pid,
        );
    }
    match read_sidecar_response_line_with_timeout(
        &sidecar.response_rx,
        SIDECAR_STATUS_RESPONSE_TIMEOUT,
    ) {
        Ok(line) => parse_sidecar_response(&line, &request_id, path_hash, pid),
        Err(result) => {
            let _ = sidecar.child.kill();
            let _ = sidecar.child.wait();
            let _ = sessions.remove(&stream_id);
            with_process_identity(result, path_hash, pid)
        }
    }
}

fn stop_audio_sidecar_prewarm(payload: Value) -> AudioSidecarCallResult {
    let prewarm_id = payload
        .get("prewarmId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .chars()
        .take(96)
        .collect::<String>();
    if prewarm_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "prewarmId": "",
                "reason": "missingPrewarmId",
            }),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_prewarm_sidecars();
    let Some(sidecar) = sessions.get_mut(&prewarm_id) else {
        if let Some(result) = cached_prewarm_stop_result(&prewarm_id) {
            return result;
        }
        let executable_available = audio_sidecar_executable_available();
        let reason = if executable_available {
            "noActivePrewarm"
        } else {
            "noRustAudioSidecar"
        };
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "stopped": false,
                "prewarmId": prewarm_id,
                "reason": reason,
            }),
            executable_available,
            executable_path_hash: None,
            pid: None,
        };
    };
    sidecar.prewarm_stop_pending = true;
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(
        &request_id,
        "prewarmStop",
        json!({
            "prewarmId": prewarm_id,
        }),
    );
    let path_hash = sidecar.path_hash.clone();
    let pid = Some(sidecar.pid);
    let mut result = if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
        unavailable_result(
            "audioSidecarWriteFailed",
            err,
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
                "prewarmId": prewarm_id,
                "stopped": false,
            }),
            path_hash.clone(),
            pid,
        )
    } else {
        match read_sidecar_response_line(&sidecar.response_rx) {
            Ok(line) => parse_sidecar_response(&line, &request_id, path_hash.clone(), pid),
            Err(result) => with_process_identity(result, path_hash.clone(), pid),
        }
    };
    let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
    let exit = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    confirm_prewarm_stop_after_exit(&mut result, &prewarm_id, &exit);
    if let Some(object) = result.payload.as_object_mut() {
        object.insert(
            "sidecarUptimeMs".to_string(),
            json!(sidecar
                .started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u64::MAX)) as u64),
        );
        object.insert(
            "exitStatus".to_string(),
            json!(exit.status.as_ref().and_then(|value| value.code())),
        );
        insert_sidecar_exit_info_fields(object, &exit);
        object.insert("sidecarPid".to_string(), json!(sidecar.pid));
        object.insert("sidecarPathHash".to_string(), json!(path_hash));
    }
    if exit.status.is_some() {
        sessions.remove(&prewarm_id);
        cache_prewarm_stop_result(&prewarm_id, &result);
    }
    result
}

fn confirm_prewarm_stop_after_exit(
    result: &mut AudioSidecarCallResult,
    prewarm_id: &str,
    exit: &SidecarExitInfo,
) {
    let process_exited = exit.status.is_some();
    if !result.payload.is_object() {
        result.payload = json!({});
    }
    let object = result.payload.as_object_mut().unwrap();
    object.insert("prewarmId".to_string(), json!(prewarm_id));
    object.insert("processExited".to_string(), json!(process_exited));
    object.insert("stopped".to_string(), json!(process_exited));
    if process_exited {
        if let Some(error) = result.error_code.take() {
            object.insert("stopCommandError".to_string(), json!(error));
        }
        result.fallback_reason = None;
        result.success = true;
    } else {
        result.success = false;
        result.error_code = Some("audioPrewarmStopUnconfirmed".to_string());
        result.fallback_reason =
            Some("Microphone producer process exit was not confirmed".to_string());
    }
}

fn status_audio_sidecar_prewarm(payload: Value) -> AudioSidecarCallResult {
    let prewarm_id = payload_prewarm_id(&payload);
    if prewarm_id.is_empty() {
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "active": false,
                "prewarmId": "",
                "reason": "missingPrewarmId",
            }),
            executable_available: audio_sidecar_executable_available(),
            executable_path_hash: None,
            pid: None,
        };
    }

    let mut sessions = lock_active_audio_prewarm_sidecars();
    if !sessions.contains_key(&prewarm_id) {
        let executable_available = audio_sidecar_executable_available();
        let reason = if executable_available {
            "noActivePrewarm"
        } else {
            "noRustAudioSidecar"
        };
        return AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "active": false,
                "prewarmId": prewarm_id,
                "reason": reason,
            }),
            executable_available,
            executable_path_hash: None,
            pid: None,
        };
    }
    if sessions[&prewarm_id].prewarm_stop_pending {
        return unavailable_result(
            "audioPrewarmStopPending",
            "The previous microphone producer is still stopping",
            json!({"active": false, "prewarmId": prewarm_id, "reason": "prewarmStopPending"}),
            sessions[&prewarm_id].path_hash.clone(),
            Some(sessions[&prewarm_id].pid),
        );
    }

    let exited = {
        let sidecar = sessions.get_mut(&prewarm_id).unwrap();
        match sidecar.child.try_wait() {
            Ok(Some(status)) => Some((status, sidecar.path_hash.clone(), sidecar.pid)),
            Ok(None) => None,
            Err(err) => {
                let path_hash = sidecar.path_hash.clone();
                let pid = sidecar.pid;
                sidecar.prewarm_stop_pending = true;
                let mut result = unavailable_result(
                    "audioPrewarmStopPending",
                    format!("Rust audio prewarm status check failed: {err}"),
                    json!({
                        "sidecar": AUDIO_SIDECAR_NAME,
                        "active": false,
                        "prewarmId": prewarm_id,
                        "reason": "prewarmStopPending",
                    }),
                    path_hash,
                    Some(pid),
                );
                if let Some(object) = result.payload.as_object_mut() {
                    object.insert("sidecarPid".to_string(), json!(pid));
                }
                return result;
            }
        }
    };
    if let Some((status, path_hash, pid)) = exited {
        let _ = sessions.remove(&prewarm_id);
        let mut result = AudioSidecarCallResult {
            success: true,
            error_code: None,
            fallback_reason: None,
            payload: json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "active": false,
                "prewarmId": prewarm_id,
                "reason": "prewarmProcessExited",
                "exitStatus": status.code(),
                "sidecarPid": pid,
                "sidecarPathHash": path_hash,
            }),
            executable_available: true,
            executable_path_hash: path_hash,
            pid: Some(pid),
        };
        let exit = SidecarExitInfo {
            status: Some(status),
            killed_after_timeout: false,
            wait_error: None,
        };
        confirm_prewarm_stop_after_exit(&mut result, &prewarm_id, &exit);
        cache_prewarm_stop_result(&prewarm_id, &result);
        return result;
    }

    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(
        &request_id,
        "prewarmStatus",
        json!({
            "prewarmId": prewarm_id,
        }),
    );

    let mut exit_after_status_error = None;
    let mut response = {
        let sidecar = sessions.get_mut(&prewarm_id).unwrap();
        let path_hash = sidecar.path_hash.clone();
        let pid = Some(sidecar.pid);
        if let Err(err) = write_sidecar_json_line(&mut sidecar.stdin, &request) {
            exit_after_status_error = Some(wait_for_sidecar_exit_or_kill(
                &mut sidecar.child,
                Duration::ZERO,
            ));
            unavailable_result(
                "audioSidecarWriteFailed",
                err,
                json!({
                    "sidecar": AUDIO_SIDECAR_NAME,
                    "active": false,
                    "prewarmId": prewarm_id,
                    "reason": "prewarmStatusWriteFailed",
                }),
                path_hash,
                pid,
            )
        } else {
            match read_sidecar_response_line_with_timeout(
                &sidecar.response_rx,
                SIDECAR_STATUS_RESPONSE_TIMEOUT,
            ) {
                Ok(line) => parse_sidecar_response(&line, &request_id, path_hash.clone(), pid),
                Err(result) => {
                    exit_after_status_error = Some(wait_for_sidecar_exit_or_kill(
                        &mut sidecar.child,
                        Duration::ZERO,
                    ));
                    with_process_identity(result, path_hash, pid)
                }
            }
        }
    };

    if let Some(exit) = exit_after_status_error {
        if exit.status.is_some() {
            let _ = sessions.remove(&prewarm_id);
            let mut stop_result = response.clone();
            confirm_prewarm_stop_after_exit(&mut stop_result, &prewarm_id, &exit);
            cache_prewarm_stop_result(&prewarm_id, &stop_result);
        } else if let Some(sidecar) = sessions.get_mut(&prewarm_id) {
            sidecar.prewarm_stop_pending = true;
            response.error_code = Some("audioPrewarmStopPending".to_string());
            response.fallback_reason =
                Some("Microphone producer process exit was not confirmed".to_string());
            response.payload = json!({
                "active": false,
                "prewarmId": prewarm_id,
                "reason": "prewarmStopPending",
            });
        }
    }

    if response.success
        && !response
            .payload
            .get("active")
            .and_then(Value::as_bool)
            .unwrap_or(false)
    {
        drop(sessions);
        let stop_result = stop_audio_sidecar_prewarm(json!({"prewarmId": prewarm_id}));
        if !stop_result.success {
            return unavailable_result(
                "audioPrewarmStopPending",
                "Microphone producer process exit was not confirmed",
                json!({"active": false, "prewarmId": prewarm_id, "reason": "prewarmStopPending"}),
                stop_result.executable_path_hash,
                stop_result.pid,
            );
        }
    }
    response
}

fn call_audio_sidecar_command_once(
    program: &Path,
    command: &str,
    payload: Value,
) -> AudioSidecarCallResult {
    let request_id = Uuid::new_v4().simple().to_string();
    let request = sidecar_request(&request_id, command, payload);
    let shutdown = shutdown_request();
    let path_hash = Some(hash_sensitive_identifier(&program.display().to_string()));
    let mut sidecar = match spawn_audio_sidecar_process(program, path_hash.clone()) {
        Ok(sidecar) => sidecar,
        Err(result) => return result,
    };

    let write_result = (|| -> Result<(), String> {
        write_sidecar_json_line(&mut sidecar.stdin, &request)?;
        write_sidecar_json_line(&mut sidecar.stdin, &shutdown)?;
        Ok(())
    })();

    if let Err(err) = write_result {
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
        Err(result) => with_process_identity(result, path_hash.clone(), Some(sidecar.pid)),
    };
    let exit = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    if response.error_code.as_deref() == Some("audioSidecarEmptyResponse") {
        return with_exit_status(response, &exit);
    }
    response
}

fn spawn_audio_sidecar_process(
    program: &Path,
    path_hash: Option<String>,
) -> Result<ActiveAudioSidecar, AudioSidecarCallResult> {
    let mut process = Command::new(program);
    process
        .arg("--stdio")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    hide_child_console_window(&mut process);

    let mut child = process.spawn().map_err(|err| {
        unavailable_result(
            "audioSidecarSpawnFailed",
            format!("Rust audio sidecar spawn failed: {err}"),
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash.clone(),
            None,
        )
    })?;
    let pid = child.id();
    let Some(stdin) = child.stdin.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(unavailable_result(
            "audioSidecarPipeUnavailable",
            "Rust audio sidecar stdin was unavailable",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash.clone(),
            Some(pid),
        ));
    };
    let Some(stdout) = child.stdout.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(unavailable_result(
            "audioSidecarPipeUnavailable",
            "Rust audio sidecar stdout was unavailable",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            path_hash.clone(),
            Some(pid),
        ));
    };
    let (response_tx, response_rx) = mpsc::channel();
    thread::Builder::new()
        .name("scriber-audio-sidecar-stdout".to_string())
        .spawn(move || {
            let mut stdout = BufReader::new(stdout);
            let mut line = String::new();
            loop {
                line.clear();
                match read_json_line_limited(&mut stdout, &mut line) {
                    Ok(0) => {
                        let _ = response_tx.send(SidecarOutput::Eof);
                        break;
                    }
                    Ok(_) if line.trim().is_empty() => continue,
                    Ok(_) => {
                        if response_tx
                            .send(SidecarOutput::Line(std::mem::take(&mut line)))
                            .is_err()
                        {
                            break;
                        }
                    }
                    Err(err) => {
                        let _ = response_tx.send(SidecarOutput::ReadError(err.to_string()));
                        break;
                    }
                }
            }
        })
        .map_err(|err| {
            let _ = child.kill();
            let _ = child.wait();
            unavailable_result(
                "audioSidecarReaderSpawnFailed",
                format!("Rust audio sidecar stdout reader failed to start: {err}"),
                json!({
                    "sidecar": AUDIO_SIDECAR_NAME,
                    "sidecarExecutableAvailable": true,
                }),
                path_hash.clone(),
                Some(pid),
            )
        })?;
    Ok(ActiveAudioSidecar {
        child,
        stdin,
        response_rx,
        path_hash,
        pid,
        started_at: Instant::now(),
        capture_artifact_lease: None,
        prewarm_stop_pending: false,
    })
}

fn read_json_line_limited<R: BufRead>(reader: &mut R, line: &mut String) -> io::Result<usize> {
    line.clear();
    let bytes_read = reader
        .take((SIDECAR_JSON_LINE_MAX_BYTES + 1) as u64)
        .read_line(line)?;
    if bytes_read > SIDECAR_JSON_LINE_MAX_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "audio sidecar response line exceeded limit",
        ));
    }
    Ok(bytes_read)
}

fn sidecar_request(request_id: &str, command: &str, payload: Value) -> Value {
    json!({
        "protocolVersion": AUDIO_SIDECAR_PROTOCOL_VERSION,
        "requestId": request_id,
        "command": command,
        "payload": payload,
    })
}

fn shutdown_request() -> Value {
    sidecar_request(&Uuid::new_v4().simple().to_string(), "shutdown", json!({}))
}

fn write_sidecar_json_line(stdin: &mut ChildStdin, value: &Value) -> Result<(), String> {
    writeln!(stdin, "{value}").map_err(|err| format!("sidecar request write failed: {err}"))?;
    stdin
        .flush()
        .map_err(|err| format!("sidecar stdin flush failed: {err}"))
}

fn read_sidecar_response_line(
    response_rx: &Receiver<SidecarOutput>,
) -> Result<String, AudioSidecarCallResult> {
    read_sidecar_response_line_with_timeout(response_rx, SIDECAR_RESPONSE_TIMEOUT)
}

fn read_sidecar_response_line_with_timeout(
    response_rx: &Receiver<SidecarOutput>,
    timeout: Duration,
) -> Result<String, AudioSidecarCallResult> {
    match response_rx.recv_timeout(timeout) {
        Ok(SidecarOutput::Line(line)) => Ok(line),
        Ok(SidecarOutput::Eof) | Err(RecvTimeoutError::Disconnected) => Err(unavailable_result(
            "audioSidecarEmptyResponse",
            "Rust audio sidecar returned no response",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            None,
            None,
        )),
        Ok(SidecarOutput::ReadError(err)) => Err(unavailable_result(
            "audioSidecarReadFailed",
            format!("Rust audio sidecar read failed: {err}"),
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
            }),
            None,
            None,
        )),
        Err(RecvTimeoutError::Timeout) => Err(unavailable_result(
            "audioSidecarResponseTimeout",
            "Rust audio sidecar response timed out",
            json!({
                "sidecar": AUDIO_SIDECAR_NAME,
                "sidecarExecutableAvailable": true,
                "responseTimeoutMs": timeout.as_millis().min(u128::from(u64::MAX)) as u64,
            }),
            None,
            None,
        )),
    }
}

fn stop_sidecar_process(stream_id: &str, sidecar: &mut ActiveAudioSidecar, reason: &str) {
    stop_sidecar_process_with_command(stream_id, "streamId", "captureStop", sidecar, reason);
}

fn stop_prewarm_sidecar_process(prewarm_id: &str, sidecar: &mut ActiveAudioSidecar, reason: &str) {
    stop_sidecar_process_with_command(prewarm_id, "prewarmId", "prewarmStop", sidecar, reason);
}

fn stop_meeting_sidecar_process(
    meeting_capture_id: &str,
    sidecar: &mut ActiveAudioSidecar,
    reason: &str,
) {
    stop_sidecar_process_with_command(
        meeting_capture_id,
        "meetingCaptureId",
        "meetingCaptureStop",
        sidecar,
        reason,
    );
}

fn stop_sidecar_process_with_command(
    session_id: &str,
    id_key: &str,
    stop_command: &str,
    sidecar: &mut ActiveAudioSidecar,
    reason: &str,
) {
    if !session_id.is_empty() {
        let mut stop_payload = serde_json::Map::new();
        stop_payload.insert(id_key.to_string(), json!(session_id));
        stop_payload.insert("reason".to_string(), json!(reason));
        let _ = write_sidecar_json_line(
            &mut sidecar.stdin,
            &sidecar_request(
                &Uuid::new_v4().simple().to_string(),
                stop_command,
                Value::Object(stop_payload),
            ),
        );
    }
    let _ = write_sidecar_json_line(&mut sidecar.stdin, &shutdown_request());
    let _ = wait_for_sidecar_exit_or_kill(&mut sidecar.child, SIDECAR_SHUTDOWN_TIMEOUT);
    if let Some(lease) = sidecar.capture_artifact_lease.take() {
        let _ = cleanup_or_retain_capture_artifact_lease(lease);
    }
}

fn with_process_identity(
    mut result: AudioSidecarCallResult,
    path_hash: Option<String>,
    pid: Option<u32>,
) -> AudioSidecarCallResult {
    result.executable_available = path_hash.is_some();
    result.executable_path_hash = path_hash;
    result.pid = pid;
    result
}

fn wait_for_sidecar_exit_or_kill(child: &mut Child, timeout: Duration) -> SidecarExitInfo {
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return SidecarExitInfo {
                    status: Some(status),
                    killed_after_timeout: false,
                    wait_error: None,
                };
            }
            Ok(None) => {
                if started.elapsed() >= timeout {
                    // A failed kill is not permission to wait indefinitely on
                    // a still-running producer, nor evidence that it exited.
                    let wait_result = child.kill().and_then(|()| child.wait());
                    return SidecarExitInfo {
                        status: wait_result.as_ref().ok().copied(),
                        killed_after_timeout: true,
                        wait_error: wait_result.err().map(|err| err.to_string()),
                    };
                }
                thread::sleep(SIDECAR_SHUTDOWN_POLL_INTERVAL.min(timeout));
            }
            Err(err) => {
                let wait_result = child.kill().and_then(|()| child.wait());
                return SidecarExitInfo {
                    status: wait_result.as_ref().ok().copied(),
                    killed_after_timeout: true,
                    wait_error: Some(match wait_result.err() {
                        Some(kill_err) => format!("{err}; termination failed: {kill_err}"),
                        None => err.to_string(),
                    }),
                };
            }
        }
    }
}

fn insert_sidecar_exit_info_fields(
    object: &mut serde_json::Map<String, Value>,
    exit: &SidecarExitInfo,
) {
    object.insert(
        "sidecarKilledAfterTimeout".to_string(),
        json!(exit.killed_after_timeout),
    );
    object.insert(
        "sidecarWaitError".to_string(),
        json!(exit.wait_error.as_deref()),
    );
}

fn with_exit_status(
    mut result: AudioSidecarCallResult,
    exit: &SidecarExitInfo,
) -> AudioSidecarCallResult {
    if let Some(object) = result.payload.as_object_mut() {
        object.insert(
            "exitStatus".to_string(),
            json!(exit.status.as_ref().and_then(|value| value.code())),
        );
        insert_sidecar_exit_info_fields(object, exit);
    }
    result
}

#[cfg(windows)]
fn cleanup_stray_audio_sidecar_processes_for(program: Option<&Path>, _reason: &str) -> usize {
    let Some(program) = program else {
        return 0;
    };
    let target_path = normalized_process_path(program);
    if target_path.is_empty() {
        return 0;
    }

    let current_pid = unsafe { GetCurrentProcessId() };
    let mut stopped = 0usize;
    for pid in matching_audio_sidecar_process_ids(&target_path) {
        if pid == current_pid {
            continue;
        }
        if terminate_process_by_id(pid) {
            stopped = stopped.saturating_add(1);
        }
    }
    stopped
}

#[cfg(not(windows))]
fn cleanup_stray_audio_sidecar_processes_for(_program: Option<&Path>, _reason: &str) -> usize {
    0
}

#[cfg(windows)]
fn matching_audio_sidecar_process_ids(target_path: &str) -> Vec<u32> {
    let snapshot = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    if snapshot == INVALID_HANDLE_VALUE {
        return Vec::new();
    }

    let mut pids = Vec::new();
    let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
    entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
    let mut has_entry = unsafe { Process32FirstW(snapshot, &mut entry) } != 0;
    while has_entry {
        let exe_name = wide_process_name(&entry.szExeFile);
        if audio_sidecar_executable_names()
            .iter()
            .any(|allowed| exe_name.eq_ignore_ascii_case(allowed))
        {
            if let Some(path) = process_image_path(entry.th32ProcessID) {
                if normalized_process_path(&path) == target_path {
                    pids.push(entry.th32ProcessID);
                }
            }
        }
        has_entry = unsafe { Process32NextW(snapshot, &mut entry) } != 0;
    }
    unsafe {
        let _ = CloseHandle(snapshot);
    }
    pids
}

#[cfg(windows)]
fn process_image_path(pid: u32) -> Option<PathBuf> {
    let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if handle.is_null() {
        return None;
    }
    let mut buffer = vec![0u16; 32_768];
    let mut size = buffer.len() as u32;
    let ok = unsafe { QueryFullProcessImageNameW(handle, 0, buffer.as_mut_ptr(), &mut size) };
    unsafe {
        let _ = CloseHandle(handle);
    }
    if ok == 0 || size == 0 {
        return None;
    }
    buffer.truncate(size as usize);
    Some(PathBuf::from(String::from_utf16_lossy(&buffer)))
}

#[cfg(windows)]
fn terminate_process_by_id(pid: u32) -> bool {
    let handle = unsafe { OpenProcess(PROCESS_TERMINATE, 0, pid) };
    if handle.is_null() {
        return false;
    }
    let terminated = unsafe { TerminateProcess(handle, 0) } != 0;
    unsafe {
        let _ = CloseHandle(handle);
    }
    terminated
}

#[cfg(windows)]
fn normalized_process_path(path: &Path) -> String {
    path.canonicalize()
        .unwrap_or_else(|_| path.to_path_buf())
        .to_string_lossy()
        .replace('/', "\\")
        .trim()
        .to_ascii_lowercase()
}

#[cfg(windows)]
fn wide_process_name(raw: &[u16]) -> String {
    let len = raw
        .iter()
        .position(|value| *value == 0)
        .unwrap_or(raw.len());
    String::from_utf16_lossy(&raw[..len])
}

fn parse_sidecar_response(
    raw: &str,
    expected_request_id: &str,
    path_hash: Option<String>,
    pid: Option<u32>,
) -> AudioSidecarCallResult {
    let parsed = match serde_json::from_str::<Value>(raw) {
        Ok(Value::Object(map)) => Value::Object(map),
        Ok(_) => {
            return unavailable_result(
                "audioSidecarInvalidResponse",
                "Rust audio sidecar response was not an object",
                json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
                path_hash,
                pid,
            )
        }
        Err(err) => {
            return unavailable_result(
                "audioSidecarInvalidJson",
                format!("Rust audio sidecar returned invalid JSON: {err}"),
                json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
                path_hash,
                pid,
            )
        }
    };

    if parsed.get("protocolVersion").and_then(Value::as_str) != Some(AUDIO_SIDECAR_PROTOCOL_VERSION)
    {
        return unavailable_result(
            "audioSidecarProtocolMismatch",
            "Rust audio sidecar protocolVersion mismatch",
            json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
            path_hash,
            pid,
        );
    }
    if parsed.get("requestId").and_then(Value::as_str) != Some(expected_request_id) {
        return unavailable_result(
            "audioSidecarRequestMismatch",
            "Rust audio sidecar requestId mismatch",
            json!({"sidecar": AUDIO_SIDECAR_NAME, "sidecarExecutableAvailable": true}),
            path_hash,
            pid,
        );
    }
    let success = parsed
        .get("success")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    AudioSidecarCallResult {
        success,
        error_code: parsed
            .get("errorCode")
            .and_then(Value::as_str)
            .map(str::to_string),
        fallback_reason: parsed
            .get("fallbackReason")
            .and_then(Value::as_str)
            .map(str::to_string),
        payload: parsed.get("payload").cloned().unwrap_or_else(|| json!({})),
        executable_available: true,
        executable_path_hash: path_hash,
        pid,
    }
}

fn unavailable_result(
    code: impl Into<String>,
    reason: impl Into<String>,
    payload: Value,
    executable_path_hash: Option<String>,
    pid: Option<u32>,
) -> AudioSidecarCallResult {
    AudioSidecarCallResult {
        success: false,
        error_code: Some(code.into()),
        fallback_reason: Some(reason.into()),
        payload,
        executable_available: executable_path_hash.is_some(),
        executable_path_hash,
        pid,
    }
}

fn find_audio_sidecar_executable() -> Option<PathBuf> {
    if let Ok(raw) = env::var(AUDIO_SIDECAR_EXE_ENV) {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let path = PathBuf::from(trimmed);
            if is_allowed_audio_sidecar_executable_name(&path) && path.is_file() {
                return Some(path);
            }
        }
    }
    find_audio_sidecar_executable_in_dirs(
        &audio_sidecar_executable_dirs(),
        audio_sidecar_executable_names(),
    )
}

fn audio_sidecar_executable_dirs() -> Vec<PathBuf> {
    let exe_parent = env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf));
    let current_dir = env::current_dir().ok();
    audio_sidecar_executable_dirs_for(exe_parent.as_deref(), current_dir.as_deref())
}

fn audio_sidecar_executable_dirs_for(
    exe_parent: Option<&Path>,
    current_dir: Option<&Path>,
) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    if let Some(parent) = exe_parent {
        push_unique_dir(&mut dirs, parent.to_path_buf());
        push_unique_dir(&mut dirs, parent.join("audio-sidecar"));
        push_unique_dir(&mut dirs, parent.join("resources").join("audio-sidecar"));
        push_unique_dir(&mut dirs, parent.join("resources"));
    }
    if let Some(current_dir) = current_dir {
        push_unique_dir(&mut dirs, current_dir.to_path_buf());
        push_unique_dir(&mut dirs, current_dir.join("audio-sidecar"));
        push_unique_dir(
            &mut dirs,
            current_dir.join("resources").join("audio-sidecar"),
        );
    }
    dirs
}

fn find_audio_sidecar_executable_in_dirs(dirs: &[PathBuf], names: &[&str]) -> Option<PathBuf> {
    for dir in dirs {
        for name in names {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn is_allowed_audio_sidecar_executable_name(path: &Path) -> bool {
    let Some(file_name) = path.file_name().and_then(|name| name.to_str()) else {
        return false;
    };
    audio_sidecar_executable_names()
        .iter()
        .any(|allowed| file_name.eq_ignore_ascii_case(allowed))
}

#[cfg(windows)]
fn audio_sidecar_executable_names() -> &'static [&'static str] {
    &[
        "scriber-audio-sidecar.exe",
        "scriber-audio-sidecar-x86_64-pc-windows-msvc.exe",
    ]
}

#[cfg(not(windows))]
fn audio_sidecar_executable_names() -> &'static [&'static str] {
    &[
        "scriber-audio-sidecar",
        "scriber-audio-sidecar-x86_64-unknown-linux-gnu",
        "scriber-audio-sidecar-aarch64-apple-darwin",
        "scriber-audio-sidecar-x86_64-apple-darwin",
    ]
}

fn push_unique_dir(dirs: &mut Vec<PathBuf>, dir: PathBuf) {
    if !dirs.iter().any(|existing| existing == &dir) {
        dirs.push(dir);
    }
}

fn hash_sensitive_identifier(raw: &str) -> String {
    let mut hash = 0xcbf29ce484222325u64;
    for byte in raw.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{hash:016x}")
}

#[cfg(windows)]
fn hide_child_console_window(command: &mut Command) {
    command.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(windows))]
fn hide_child_console_window(_command: &mut Command) {}

#[cfg(test)]
mod tests {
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
                .map(|_| with_audio_lifecycle_lane(command, || {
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
                }))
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

        let result =
            parse_sidecar_response(&response, "expected", Some("hash".to_string()), Some(1));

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
}
