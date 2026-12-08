mod audio_codec;
mod audio_frame_pipe;
mod audio_prepare;
mod meeting_aec;
mod redaction;

use audio_codec::{
    codec_attestation_payload, EncoderImplementation, EncoderPlan, SharedPcmSegment,
};
use audio_frame_pipe::{
    AudioFrameHeader, AUDIO_FRAME_FLAG_END_OF_STREAM, AUDIO_FRAME_FLAG_PREBUFFER,
    AUDIO_FRAME_HEADER_LEN, AUDIO_FRAME_VERSION,
};
use audio_prepare::{AudioPreparationSubmit, AudioPreparationWorker, CaptureArtifactTarget};
use meeting_aec::{MeetingEnhancer, MEETING_AEC_FRAME_SAMPLES, MEETING_OUTPUT_SAMPLES};
use redaction::hash_sensitive_identifier;
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::{
    env,
    ffi::c_void,
    io::{self, BufRead, Read, Write},
    path::PathBuf,
    process::ExitCode,
    sync::{
        atomic::{AtomicBool, AtomicU8, Ordering},
        mpsc::{self, Sender, TryRecvError},
        Arc, Mutex,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
use uuid::Uuid;

#[cfg(windows)]
use std::ptr::{null, null_mut};

#[cfg(windows)]
use windows_sys::Win32::{
    Foundation::{
        CloseHandle, GetLastError, ERROR_NO_DATA, ERROR_PIPE_BUSY, ERROR_PIPE_CONNECTED,
        ERROR_PIPE_LISTENING, GENERIC_READ, HANDLE, INVALID_HANDLE_VALUE,
    },
    Storage::FileSystem::{
        CreateFileW, FlushFileBuffers, ReadFile, WriteFile, FILE_ATTRIBUTE_NORMAL, OPEN_EXISTING,
        PIPE_ACCESS_OUTBOUND,
    },
    System::Performance::{QueryPerformanceCounter, QueryPerformanceFrequency},
    System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, SetNamedPipeHandleState,
        PIPE_NOWAIT, PIPE_READMODE_BYTE, PIPE_TYPE_BYTE, PIPE_WAIT,
    },
    System::Threading::{CreateEventW, SetEvent, WaitForMultipleObjects},
};

#[cfg(windows)]
use windows::{
    core::GUID,
    Win32::{
        Media::Audio::{
            eCapture, eConsole, eRender, IAudioCaptureClient, IAudioClient, IMMDevice,
            IMMDeviceEnumerator, MMDeviceEnumerator, AUDCLNT_BUFFERFLAGS_SILENT,
            AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            AUDCLNT_STREAMFLAGS_LOOPBACK, DEVICE_STATE_ACTIVE, WAVEFORMATEX, WAVEFORMATEXTENSIBLE,
            WAVE_FORMAT_PCM,
        },
        System::Com::{
            CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
            COINIT_MULTITHREADED,
        },
    },
};

const SIDECAR_PROTOCOL_VERSION: &str = "1";
const SIDECAR_NAME: &str = "scriber-audio-sidecar";
const SIDECAR_JSON_LINE_MAX_BYTES: usize = 1024 * 1024;
const SYNTHETIC_CAPTURE_ENV: &str = "SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE";
const SYNTHETIC_SIGNAL_ENV: &str = "SCRIBER_RUST_AUDIO_SYNTHETIC_SIGNAL";
const SYNTHETIC_MIC_PCM_ENV: &str = "SCRIBER_RUST_AUDIO_SYNTHETIC_MIC_PCM_S16LE_48000_MONO_PATH";
const SYNTHETIC_LIVE_MIC_PCM_ENV: &str =
    "SCRIBER_RUST_AUDIO_SYNTHETIC_LIVE_MIC_PCM_S16LE_16000_MONO_PATH";
const PROVIDER_REPLAY_RUN_ID_ENV: &str = "SCRIBER_B7_PROVIDER_REPLAY_RUN_ID";
const PROVIDER_REPLAY_FIXTURE_EXACT_END_INTERRUPTED: &str =
    "providerReplayFixtureExactEndInterrupted";
const SYNTHETIC_PCM_MAX_BYTES: u64 = 64 * 1024 * 1024;
const WASAPI_CAPTURE_ENV: &str = "SCRIBER_RUST_AUDIO_WASAPI_CAPTURE";
const DISABLE_WASAPI_CAPTURE_ENV: &str = "SCRIBER_RUST_AUDIO_DISABLE_WASAPI_CAPTURE";
const FRAME_PIPE_CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const FRAME_PIPE_WRITE_TIMEOUT: Duration = Duration::from_millis(500);
const PREWARM_BURST_WRITE_TIMEOUT: Duration = Duration::from_secs(2);
const PREWARM_PROMOTION_ACCEPT_TIMEOUT: Duration = Duration::from_secs(1);
const PREWARM_PROMOTION_ACCEPTED_COMPLETION_TIMEOUT: Duration = Duration::from_millis(500);
const PREWARM_PROMOTION_ENDPOINT_RESOLUTION_TIMEOUT: Duration = Duration::from_millis(300);
const PROMOTED_CAPTURE_STOP_JOIN_TIMEOUT: Duration = Duration::from_millis(750);
static PROMOTION_ENDPOINT_RESOLVER_ACTIVE: AtomicBool = AtomicBool::new(false);
// Handoff blocks are retained only while the replacement WASAPI client is
// being initialized.  Keep that queue bounded without making the prewarm
// worker wait on the capture writer.  A limit breach fails the capture
// visibly; it must never silently turn into a successful handoff with missing
// audio.
const PREWARM_HANDOFF_TAIL_MIN_BYTES: usize = 8 * 1024 * 1024;
const PREWARM_HANDOFF_TAIL_MAX_BYTES: usize = 64 * 1024 * 1024;
const IN_PLACE_PREWARM_HANDOFF_MODE: &str = "in-place-iaudio-client-promotion";
const WAVE_FORMAT_IEEE_FLOAT_TAG: u16 = 3;
const WAVE_FORMAT_EXTENSIBLE_TAG: u16 = 0xfffe;

#[cfg(windows)]
fn query_performance_timestamp_ns() -> Option<i64> {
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
    ((i128::from(ticks) * 1_000_000_000_i128) / i128::from(frequency))
        .try_into()
        .ok()
}

#[cfg(not(windows))]
fn query_performance_timestamp_ns() -> Option<i64> {
    None
}

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct WasapiInitializeArgs {
    stream_flags: u32,
    buffer_duration_100ns: i64,
    periodicity_100ns: i64,
}

#[cfg(windows)]
fn wasapi_shared_initialize_args(capture_kind: &str) -> WasapiInitializeArgs {
    WasapiInitializeArgs {
        stream_flags: if capture_kind.eq_ignore_ascii_case("loopback") {
            AUDCLNT_STREAMFLAGS_LOOPBACK
        } else {
            0
        },
        buffer_duration_100ns: 1_000_000,
        // Shared-mode clients must pass zero. Loopback is represented solely
        // by stream_flags and must never leak into this timing argument.
        periodicity_100ns: 0,
    }
}
#[cfg(windows)]
const KSDATAFORMAT_SUBTYPE_PCM: GUID = GUID::from_u128(0x00000001_0000_0010_8000_00aa00389b71);
#[cfg(windows)]
const KSDATAFORMAT_SUBTYPE_IEEE_FLOAT: GUID =
    GUID::from_u128(0x00000003_0000_0010_8000_00aa00389b71);

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let result = match args.first().map(String::as_str) {
        Some("--self-test") => write_json_line(&self_test_payload()),
        Some("--stdio") => run_stdio_loop(),
        Some("--help") | Some("-h") => {
            println!("{SIDECAR_NAME} --self-test | --stdio");
            Ok(())
        }
        Some(other) => {
            eprintln!("unsupported argument: {other}");
            Err(())
        }
        None => write_json_line(&self_test_payload()),
    };
    if result.is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn run_stdio_loop() -> Result<(), ()> {
    let stdin = io::stdin();
    let mut stdin = stdin.lock();
    let mut stdout = io::stdout().lock();
    let mut state = AudioSidecarState::new();
    loop {
        let mut line = String::new();
        let bytes_read = read_json_line_limited(&mut stdin, &mut line).map_err(|_| ())?;
        if bytes_read == 0 {
            break;
        }
        let response = state.handle_sidecar_request(&line);
        writeln!(stdout, "{response}").map_err(|_| ())?;
        stdout.flush().map_err(|_| ())?;
        if response
            .get("payload")
            .and_then(|payload| payload.get("shutdown"))
            .and_then(Value::as_bool)
            == Some(true)
        {
            break;
        }
    }
    Ok(())
}

fn read_json_line_limited<R: BufRead>(reader: &mut R, line: &mut String) -> io::Result<usize> {
    line.clear();
    let bytes_read = reader
        .take((SIDECAR_JSON_LINE_MAX_BYTES + 1) as u64)
        .read_line(line)?;
    if bytes_read > SIDECAR_JSON_LINE_MAX_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "audio sidecar request line exceeded limit",
        ));
    }
    Ok(bytes_read)
}

fn write_json_line(payload: &Value) -> Result<(), ()> {
    let mut stdout = io::stdout().lock();
    writeln!(stdout, "{payload}").map_err(|_| ())?;
    stdout.flush().map_err(|_| ())
}

struct AudioSidecarState {
    capture_sessions: HashMap<String, CaptureSession>,
    prewarm_sessions: HashMap<String, PrewarmSession>,
    meeting_sessions: HashMap<String, MeetingCaptureSession>,
}

impl AudioSidecarState {
    fn new() -> Self {
        Self {
            capture_sessions: HashMap::new(),
            prewarm_sessions: HashMap::new(),
            meeting_sessions: HashMap::new(),
        }
    }

    fn handle_sidecar_request(&mut self, raw: &str) -> Value {
        let started = Instant::now();
        let request = match serde_json::from_str::<Value>(raw) {
            Ok(Value::Object(map)) => map,
            Ok(_) => {
                return response_payload(
                    "",
                    false,
                    "invalidRequest",
                    "request must be an object",
                    started,
                    json!({}),
                )
            }
            Err(_) => {
                return response_payload(
                    "",
                    false,
                    "invalidJson",
                    "request must be valid JSON",
                    started,
                    json!({}),
                )
            }
        };

        let request_id = request
            .get("requestId")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let protocol_version = request
            .get("protocolVersion")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if protocol_version != SIDECAR_PROTOCOL_VERSION {
            return response_payload(
                request_id,
                false,
                "protocolVersionMismatch",
                "unsupported sidecar protocolVersion",
                started,
                json!({}),
            );
        }

        let command = request
            .get("command")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let payload = request.get("payload").unwrap_or(&Value::Null);
        match command {
            "ping" => response_payload(
                request_id,
                true,
                "",
                "",
                started,
                json!({"pong": true, "sidecar": SIDECAR_NAME}),
            ),
            "capabilities" => {
                response_payload(request_id, true, "", "", started, capabilities_payload())
            }
            "captureStart" => self.handle_capture_start(request_id, payload, started),
            "captureStatus" => self.handle_capture_status(request_id, payload, started),
            "captureStop" => self.handle_capture_stop(request_id, payload, started),
            "meetingCaptureStart" => {
                self.handle_meeting_capture_start(request_id, payload, started)
            }
            "meetingCaptureStatus" => {
                self.handle_meeting_capture_status(request_id, payload, started)
            }
            "meetingCaptureStop" => self.handle_meeting_capture_stop(request_id, payload, started),
            "prewarmStart" => self.handle_prewarm_start(request_id, payload, started),
            "prewarmStatus" => self.handle_prewarm_status(request_id, payload, started),
            "prewarmStop" => self.handle_prewarm_stop(request_id, payload, started),
            "shutdown" => {
                self.stop_all_sessions("shutdown");
                response_payload(
                    request_id,
                    true,
                    "",
                    "",
                    started,
                    json!({"sidecar": SIDECAR_NAME, "shutdown": true}),
                )
            }
            _ => response_payload(
                request_id,
                false,
                "unknownCommand",
                "unsupported audio sidecar command",
                started,
                json!({}),
            ),
        }
    }

    fn handle_capture_start(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let request = match CaptureRequest::from_capture_payload(payload) {
            Ok(request) => request,
            Err(reason) => {
                let error_code = if reason == "providerReplayFixtureExactEndInvalid" {
                    "invalidPayload"
                } else {
                    "unsupportedAudioPreparation"
                };
                return response_payload(
                    request_id,
                    false,
                    error_code,
                    reason,
                    started,
                    json!({
                        "sidecar": SIDECAR_NAME,
                        "captureAvailable": false,
                        "audioPreparation": codec_attestation_payload(),
                    }),
                );
            }
        };
        if !wasapi_capture_enabled() && !synthetic_capture_enabled() {
            return response_payload(
                request_id,
                false,
                "audioCaptureUnavailable",
                "Rust audio capture is unavailable",
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "captureAvailable": false,
                    "requestedFormat": request.to_payload(),
                    "audioFrameProtocol": audio_frame_protocol_payload(),
                    "wasapiCaptureAvailable": false,
                    "syntheticFramePipeAvailable": false,
                }),
            );
        }

        match self.start_capture(request) {
            Ok(payload) => response_payload(request_id, true, "", "", started, payload),
            Err(reason) => response_payload(
                request_id,
                false,
                "audioCaptureUnavailable",
                &reason,
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "captureAvailable": false,
                    "audioFrameProtocol": audio_frame_protocol_payload(),
                    "wasapiCaptureAvailable": wasapi_capture_enabled(),
                    "syntheticFramePipeAvailable": synthetic_capture_enabled(),
                }),
            ),
        }
    }

    fn handle_capture_stop(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let stream_id = bounded_string(payload, "streamId", "", 96);
        let demote_to_prewarm = payload
            .get("demoteToPrewarm")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let stop_payload = if let Some(mut session) = self.capture_sessions.remove(&stream_id) {
            if demote_to_prewarm {
                match session.try_demote_to_prewarm("captureStopDemoteToPrewarm") {
                    Ok((prewarm_session, demote_payload)) => {
                        let new_prewarm_id = prewarm_session.prewarm_id.clone();
                        let replaced: Vec<PrewarmSession> =
                            self.prewarm_sessions.drain().map(|(_, old)| old).collect();
                        for mut old in replaced {
                            let _ = old.stop("replacedByDemotedCapture");
                        }
                        self.prewarm_sessions
                            .insert(new_prewarm_id, prewarm_session);
                        demote_payload
                    }
                    Err(mut fallback_session) => fallback_session.stop("captureStop"),
                }
            } else {
                session.stop("captureStop")
            }
        } else {
            json!({
                "sidecar": SIDECAR_NAME,
                "stopped": false,
                "streamId": stream_id,
                "reason": "noActiveCapture",
            })
        };
        response_payload(request_id, true, "", "", started, stop_payload)
    }

    fn handle_capture_status(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let stream_id = bounded_string(payload, "streamId", "", 96);
        let Some(session) = self.capture_sessions.get(&stream_id) else {
            return response_payload(
                request_id,
                true,
                "",
                "",
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "active": false,
                    "streamId": stream_id,
                    "reason": "noActiveCapture",
                }),
            );
        };

        if session.worker_finished() {
            let stop_payload = self
                .capture_sessions
                .remove(&stream_id)
                .map(|mut session| session.stop("captureStatusWorkerFinished"))
                .unwrap_or_else(|| json!({"stopped": false, "reason": "noActiveCapture"}));
            return response_payload(
                request_id,
                true,
                "",
                "",
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "active": false,
                    "streamId": stream_id,
                    "reason": "captureWorkerFinished",
                    "stop": stop_payload,
                }),
            );
        }

        response_payload(request_id, true, "", "", started, session.status())
    }

    fn handle_meeting_capture_start(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        match self.start_meeting_capture(payload) {
            Ok(payload) => response_payload(request_id, true, "", "", started, payload),
            Err(reason) => response_payload(
                request_id,
                false,
                "meetingCaptureUnavailable",
                &reason,
                started,
                json!({"sidecar": SIDECAR_NAME, "meetingCaptureAvailable": false}),
            ),
        }
    }

    fn handle_meeting_capture_status(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let meeting_capture_id = bounded_string(payload, "meetingCaptureId", "", 96);
        let value = self
            .meeting_sessions
            .get(&meeting_capture_id)
            .map(MeetingCaptureSession::status)
            .unwrap_or_else(|| {
                json!({
                    "active": false, "meetingCaptureId": meeting_capture_id,
                    "reason": "noActiveMeetingCapture"
                })
            });
        response_payload(request_id, true, "", "", started, value)
    }

    fn handle_meeting_capture_stop(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let meeting_capture_id = bounded_string(payload, "meetingCaptureId", "", 96);
        let value = self.stop_meeting_capture(&meeting_capture_id, "meetingCaptureStop");
        response_payload(request_id, true, "", "", started, value)
    }

    fn start_meeting_capture(&mut self, payload: &Value) -> Result<Value, String> {
        if !wasapi_capture_enabled() && !synthetic_capture_enabled() {
            return Err("Rust meeting capture is unavailable".to_string());
        }
        if payload
            .get("aecEnabled")
            .and_then(Value::as_bool)
            .unwrap_or(true)
            && !scriber_localvqe::cpu_supported()
        {
            return Err("LocalVQE requires an AVX2/FMA/F16C-capable CPU".into());
        }
        let meeting_clock_origin = Instant::now();
        let mut microphone_request = CaptureRequest::from_payload(payload);
        microphone_request.clock_origin = Some(meeting_clock_origin);
        microphone_request.capture_kind = "microphone".to_string();
        microphone_request.sample_rate = 48_000;
        microphone_request.channels = 1;
        microphone_request.block_size = 480;
        microphone_request.prewarm_id.clear();
        microphone_request.native_endpoint_id_hash =
            bounded_string(payload, "microphoneNativeEndpointIdHash", "", 128);
        microphone_request.device_preference =
            if microphone_request.native_endpoint_id_hash.is_empty() {
                "default".to_string()
            } else {
                "selected".to_string()
            };
        let microphone = self.start_capture(microphone_request)?;
        let microphone_stream_id = microphone
            .get("streamId")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let microphone_pipe = microphone
            .get("framePipe")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();

        let mut system_request = CaptureRequest::from_payload(payload);
        system_request.clock_origin = Some(meeting_clock_origin);
        system_request.capture_kind = "loopback".to_string();
        system_request.sample_rate = 48_000;
        system_request.channels = 1;
        system_request.block_size = 480;
        system_request.prewarm_id.clear();
        system_request.native_endpoint_id_hash =
            bounded_string(payload, "renderNativeEndpointIdHash", "", 128);
        system_request.device_preference = if system_request.native_endpoint_id_hash.is_empty() {
            "default".to_string()
        } else {
            "selected".to_string()
        };
        let system = match self.start_capture(system_request) {
            Ok(value) => value,
            Err(error) => {
                if let Some(mut session) = self.capture_sessions.remove(&microphone_stream_id) {
                    let _ = session.stop("meetingSystemCaptureFailed");
                }
                return Err(error);
            }
        };
        let system_stream_id = system
            .get("streamId")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let system_pipe = system
            .get("framePipe")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let meeting_capture_id = Uuid::new_v4().simple().to_string();
        let aec_enabled = payload
            .get("aecEnabled")
            .and_then(Value::as_bool)
            .unwrap_or(true);
        match start_meeting_aec_relay(
            &meeting_capture_id,
            microphone_stream_id.clone(),
            system_stream_id.clone(),
            microphone_pipe,
            system_pipe,
            payload
                .get("aecDelayMs")
                .and_then(Value::as_i64)
                .unwrap_or(80)
                .clamp(0, 500) as i32,
            aec_enabled,
        ) {
            Ok((session, sources)) => {
                self.meeting_sessions
                    .insert(meeting_capture_id.clone(), session);
                Ok(json!({
                    "sidecar": SIDECAR_NAME,
                    "meetingCaptureId": meeting_capture_id,
                    "sampleRate": 16000,
                    "frameDurationMs": 10,
                    "clockMode": "windowsQueryPerformanceCounter",
                    "aecActive": aec_enabled,
                    "sources": sources,
                }))
            }
            Err(error) => {
                for stream_id in [&microphone_stream_id, &system_stream_id] {
                    if let Some(mut session) = self.capture_sessions.remove(stream_id) {
                        let _ = session.stop("meetingAecRelayStartFailed");
                    }
                }
                Err(error)
            }
        }
    }

    fn stop_meeting_capture(&mut self, meeting_capture_id: &str, reason: &str) -> Value {
        let Some(mut meeting) = self.meeting_sessions.remove(meeting_capture_id) else {
            return json!({"stopped": false, "meetingCaptureId": meeting_capture_id,
                          "reason": "noActiveMeetingCapture"});
        };
        let stream_ids = meeting.capture_stream_ids.clone();
        let relay = meeting.stop(reason);
        let sources: Vec<Value> = stream_ids
            .iter()
            .filter_map(|stream_id| {
                self.capture_sessions
                    .remove(stream_id)
                    .map(|mut session| session.stop(reason))
            })
            .collect();
        json!({"stopped": true, "meetingCaptureId": meeting_capture_id,
               "reason": reason, "relay": relay, "sources": sources})
    }

    fn handle_prewarm_start(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let request = CaptureRequest::from_payload(payload);
        if !wasapi_capture_enabled() && !synthetic_capture_enabled() {
            return response_payload(
                request_id,
                false,
                "audioPrewarmUnavailable",
                "Rust audio prewarm is unavailable",
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "prewarmAvailable": false,
                    "requestedFormat": request.to_payload(),
                    "audioFrameProtocol": audio_frame_protocol_payload(),
                    "syntheticPrewarmAvailable": false,
                    "wasapiPrewarmAvailable": false,
                }),
            );
        }

        match self.start_prewarm(request) {
            Ok(payload) => response_payload(request_id, true, "", "", started, payload),
            Err(reason) => response_payload(
                request_id,
                false,
                "audioPrewarmUnavailable",
                &reason,
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "prewarmAvailable": false,
                    "audioFrameProtocol": audio_frame_protocol_payload(),
                    "syntheticPrewarmAvailable": synthetic_capture_enabled(),
                    "wasapiPrewarmAvailable": wasapi_capture_enabled(),
                }),
            ),
        }
    }

    fn handle_prewarm_stop(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let prewarm_id = bounded_string(payload, "prewarmId", "", 96);
        let stop_payload = if let Some(mut session) = self.prewarm_sessions.remove(&prewarm_id) {
            session.stop("prewarmStop")
        } else {
            json!({
                "sidecar": SIDECAR_NAME,
                "stopped": false,
                "prewarmId": prewarm_id,
                "reason": "noActivePrewarm",
            })
        };
        response_payload(request_id, true, "", "", started, stop_payload)
    }

    fn handle_prewarm_status(
        &mut self,
        request_id: &str,
        payload: &Value,
        started: Instant,
    ) -> Value {
        let prewarm_id = bounded_string(payload, "prewarmId", "", 96);
        let Some(session) = self.prewarm_sessions.get(&prewarm_id) else {
            return response_payload(
                request_id,
                true,
                "",
                "",
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "active": false,
                    "prewarmId": prewarm_id,
                    "reason": "noActivePrewarm",
                }),
            );
        };

        if session.worker_finished() {
            let stop_payload = self
                .prewarm_sessions
                .remove(&prewarm_id)
                .map(|mut session| session.stop("prewarmStatusWorkerFinished"))
                .unwrap_or_else(|| {
                    json!({
                        "sidecar": SIDECAR_NAME,
                        "stopped": false,
                        "prewarmId": prewarm_id,
                        "reason": "noActivePrewarm",
                    })
                });
            return response_payload(
                request_id,
                true,
                "",
                "",
                started,
                json!({
                    "sidecar": SIDECAR_NAME,
                    "active": false,
                    "prewarmId": prewarm_id,
                    "reason": "prewarmWorkerFinished",
                    "stop": stop_payload,
                }),
            );
        }

        response_payload(request_id, true, "", "", started, session.status())
    }

    fn start_capture(&mut self, request: CaptureRequest) -> Result<Value, String> {
        let use_wasapi_capture = wasapi_capture_enabled();
        validate_provider_replay_fixture_exact_end_route(&request, !use_wasapi_capture, false)?;
        let result = if request.prewarm_id.trim().is_empty() {
            if use_wasapi_capture {
                start_wasapi_capture_impl(request, None, None)
            } else {
                start_synthetic_capture_impl(request, None)
            }
        } else {
            let prewarm_id = request.prewarm_id.clone();
            let Some(mut prewarm_session) = self.prewarm_sessions.remove(&prewarm_id) else {
                return Err(format!("requested prewarmId was not found: {prewarm_id}"));
            };

            if use_wasapi_capture && prewarm_session.source == "wasapi-prewarm" {
                match start_wasapi_promoted_capture(request.clone(), Box::new(prewarm_session)) {
                    Ok(result) => Ok(result),
                    Err((failure, returned_session)) => match failure.fallback {
                        PrewarmPromotionFallback::AdoptWithOverlap => {
                            start_wasapi_replacement_with_adopted_prewarm(
                                request,
                                returned_session,
                                &failure.reason,
                            )
                        }
                        PrewarmPromotionFallback::ColdWithOverlap => {
                            start_wasapi_cold_replacement_with_overlap(
                                request,
                                returned_session,
                                &failure.reason,
                            )
                        }
                        PrewarmPromotionFallback::Abort => {
                            // Once the prewarm worker atomically accepted an in-place
                            // promotion, it owns the handoff.  Starting a second capture
                            // would risk duplicating or dropping the prefix, so fail the
                            // request and let the supervisor's bounded sidecar cleanup
                            // reclaim the worker.
                            returned_session.request_stop();
                            Err(failure.reason)
                        }
                    },
                }
            } else if use_wasapi_capture {
                start_wasapi_cold_replacement_with_overlap(
                    request,
                    Box::new(prewarm_session),
                    "prewarmPromotionSourceMismatch",
                )
            } else {
                let mut adopted = match prewarm_session.begin_handoff() {
                    Ok(adopted) => adopted,
                    Err(err) => {
                        let _ = prewarm_session.stop("captureStartFailed");
                        return Err(err);
                    }
                };
                let (stop_payload, tail_blocks) =
                    prewarm_session.stop_and_finish_handoff("adoptedIntoCapture");
                adopted.append_tail(tail_blocks?, request.block_size);
                start_synthetic_capture_impl(request, Some((adopted, stop_payload)))
            }
        };
        match result {
            Ok((session, payload)) => {
                let stream_id = session.stream_id.clone();
                if let Some(mut old_session) = self.capture_sessions.remove(&stream_id) {
                    let _ = old_session.stop("duplicateStreamId");
                }
                self.capture_sessions.insert(stream_id, session);
                Ok(payload)
            }
            Err(err) => Err(err),
        }
    }

    fn start_prewarm(&mut self, request: CaptureRequest) -> Result<Value, String> {
        let result = if wasapi_capture_enabled() {
            start_wasapi_prewarm_impl(request)
        } else {
            start_synthetic_prewarm_impl(request)
        };
        let (session, payload) = result?;
        let prewarm_id = session.prewarm_id.clone();
        if let Some(mut old_session) = self.prewarm_sessions.remove(&prewarm_id) {
            let _ = old_session.stop("duplicatePrewarmId");
        }
        self.prewarm_sessions.insert(prewarm_id, session);
        Ok(payload)
    }

    fn stop_all_sessions(&mut self, reason: &str) {
        let meeting_ids: Vec<String> = self.meeting_sessions.keys().cloned().collect();
        for meeting_id in meeting_ids {
            let _ = self.stop_meeting_capture(&meeting_id, reason);
        }
        let sessions: Vec<CaptureSession> = self
            .capture_sessions
            .drain()
            .map(|(_, session)| session)
            .collect();
        for mut session in sessions {
            let _ = session.stop(reason);
        }
        let prewarm_sessions: Vec<PrewarmSession> = self
            .prewarm_sessions
            .drain()
            .map(|(_, session)| session)
            .collect();
        for mut session in prewarm_sessions {
            let _ = session.stop(reason);
        }
    }
}

impl Drop for AudioSidecarState {
    fn drop(&mut self) {
        self.stop_all_sessions("sidecarDrop");
    }
}

#[cfg(test)]
fn handle_sidecar_request(raw: &str) -> Value {
    let mut state = AudioSidecarState::new();
    state.handle_sidecar_request(raw)
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct CaptureRequest {
    sample_rate: u32,
    channels: u16,
    block_size: u32,
    device_preference: String,
    port_audio_label: String,
    native_endpoint_id_hash: String,
    prebuffer_ms: u32,
    prewarm_id: String,
    provider_replay_fixture_exact_end: bool,
    capture_kind: String,
    clock_origin: Option<Instant>,
    audio_preparation: Option<EncoderPlan>,
    artifact_target: Option<CaptureArtifactTarget>,
}

impl CaptureRequest {
    fn from_payload(payload: &Value) -> Self {
        Self {
            sample_rate: optional_u64(payload, "sampleRate", 16_000, 192_000).max(8_000) as u32,
            channels: optional_u64(payload, "channels", 1, 16).max(1) as u16,
            block_size: optional_u64(payload, "blockSize", 512, 16_384).max(16) as u32,
            device_preference: bounded_string(payload, "devicePreference", "default", 96),
            port_audio_label: bounded_string(payload, "portAudioLabel", "", 160),
            native_endpoint_id_hash: bounded_string(payload, "nativeEndpointIdHash", "", 64),
            // Normal always-on prewarm uses a short rolling buffer. The
            // explicit first-hotkey path may retain up to six seconds while
            // Python lazily imports Pipecat, preventing the opening words from
            // being lost without turning the microphone on before user intent.
            prebuffer_ms: optional_u64(payload, "prebufferMs", 0, 6_000) as u32,
            prewarm_id: bounded_string(payload, "prewarmId", "", 96),
            provider_replay_fixture_exact_end: false,
            capture_kind: bounded_string(payload, "captureKind", "microphone", 24),
            clock_origin: None,
            audio_preparation: None,
            artifact_target: None,
        }
    }

    fn from_capture_payload(payload: &Value) -> Result<Self, &'static str> {
        let mut request = Self::from_payload(payload);
        request.provider_replay_fixture_exact_end =
            strict_optional_bool(payload, "providerReplayFixtureExactEnd")
                .ok_or("providerReplayFixtureExactEndInvalid")?;
        request.audio_preparation =
            EncoderPlan::parse_optional(payload, request.sample_rate, request.channels)
                .map_err(|error| error.code())?;
        request.artifact_target = parse_capture_artifact_target(payload)?;
        match request
            .audio_preparation
            .as_ref()
            .map(|plan| plan.implementation)
        {
            Some(EncoderImplementation::WavPcm16FileV1) if request.artifact_target.is_none() => {
                return Err("audioPreparationArtifactLeaseMissing")
            }
            Some(EncoderImplementation::WavPcm16Virtual) if request.artifact_target.is_some() => {
                return Err("audioPreparationArtifactLeaseUnexpected")
            }
            None if request.artifact_target.is_some() => {
                return Err("audioPreparationArtifactLeaseUnexpected")
            }
            _ => {}
        }
        Ok(request)
    }

    fn to_payload(&self) -> Value {
        json!({
            "sampleRate": self.sample_rate,
            "channels": self.channels,
            "blockSize": self.block_size,
            "devicePreference": self.device_preference,
            "portAudioLabel": self.port_audio_label,
            "nativeEndpointIdHash": self.native_endpoint_id_hash,
            "prebufferMs": self.prebuffer_ms,
            "prewarmId": self.prewarm_id,
            "providerReplayFixtureExactEnd": self.provider_replay_fixture_exact_end,
            "captureKind": self.capture_kind,
            "sharedClock": self.clock_origin.is_some(),
            "audioPreparation": self
                .audio_preparation
                .as_ref()
                .map(EncoderPlan::to_payload),
        })
    }

    fn accepted_audio_preparation_payload(&self) -> Value {
        self.audio_preparation
            .as_ref()
            .map(EncoderPlan::to_payload)
            .unwrap_or(Value::Null)
    }
}

fn parse_capture_artifact_target(
    payload: &Value,
) -> Result<Option<CaptureArtifactTarget>, &'static str> {
    let Some(value) = payload.get("artifactLease") else {
        return Ok(None);
    };
    let Some(object) = value.as_object() else {
        return Err("audioPreparationArtifactLeaseInvalid");
    };
    const ALLOWED_FIELDS: [&str; 3] = ["schemaVersion", "leaseId", "path"];
    if object
        .keys()
        .any(|key| !ALLOWED_FIELDS.contains(&key.as_str()))
        || object.get("schemaVersion").and_then(Value::as_str) != Some("1")
    {
        return Err("audioPreparationArtifactLeaseInvalid");
    }
    let lease_id = object
        .get("leaseId")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if lease_id.len() != 32 || !lease_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err("audioPreparationArtifactLeaseInvalid");
    }
    let path_text = object
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if path_text.is_empty() || path_text.len() > 1_024 || path_text.contains('\0') {
        return Err("audioPreparationArtifactLeaseInvalid");
    }
    let path = PathBuf::from(path_text);
    let expected_file_name = format!("{lease_id}.wav");
    if !path.is_absolute()
        || path.file_name().and_then(|value| value.to_str()) != Some(expected_file_name.as_str())
    {
        return Err("audioPreparationArtifactLeaseInvalid");
    }
    Ok(Some(CaptureArtifactTarget {
        lease_id: lease_id.to_ascii_lowercase(),
        path,
    }))
}

#[derive(Debug, Default)]
struct CaptureWriterStats {
    connected: bool,
    frames_written: u64,
    prebuffer_frames_written: u64,
    live_frames_written: u64,
    bytes_written: u64,
    deferred_prewarm_stop: Option<Value>,
    error: Option<String>,
    eos_written: bool,
    next_sequence: u64,
    last_frame_timestamp_micros: Option<u64>,
    last_audio_frame_captured_timestamp_ns: Option<i64>,
    capture_stopped_timestamp_ns: Option<i64>,
    encoder_tail_started_timestamp_ns: Option<i64>,
    encoder_tail_completed_timestamp_ns: Option<i64>,
    audio_preparation_worker: Option<AudioPreparationWorker>,
    audio_preparation_result: Option<Value>,
}

include!("audio_sidecar_session.rs");
include!("audio_sidecar_pcm.rs");
include!("audio_sidecar_wasapi.rs");
include!("audio_sidecar_meeting.rs");

#[cfg(test)]
mod tests {
    include!("tests/audio_sidecar_test.rs");
}
