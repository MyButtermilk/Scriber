use super::*;
use std::sync::{MutexGuard, OnceLock, PoisonError};

static AUDIO_ENV_TEST_LOCK: OnceLock<Mutex<()>> = OnceLock::new();

#[cfg(windows)]
pub(super) const MEETING_BURST_FRAMES: u64 = 16;
#[cfg(windows)]
#[derive(Default)]
pub(super) struct MeetingPipeFixture {
    pub(super) relay_ready: AtomicBool,
}
#[cfg(windows)]
thread_local! {
    static MEETING_PIPE_FIXTURE: std::cell::RefCell<Option<Arc<MeetingPipeFixture>>> = const { std::cell::RefCell::new(None) };
}
#[cfg(windows)]
pub(super) fn meeting_pipe_fixture() -> Option<Arc<MeetingPipeFixture>> {
    MEETING_PIPE_FIXTURE.with(|slot| slot.borrow().clone())
}

struct EnvVarGuard {
    key: &'static str,
    old_value: Option<String>,
}

impl Drop for EnvVarGuard {
    fn drop(&mut self) {
        unsafe {
            match &self.old_value {
                Some(value) => env::set_var(self.key, value),
                None => env::remove_var(self.key),
            }
        }
    }
}

fn audio_env_test_lock() -> MutexGuard<'static, ()> {
    // A panicking test already restored its environment through the
    // EnvVarGuard drops during unwinding, so the guarded state is clean.
    // Recover the lock instead of failing every later env test with
    // "poisoned", which would hide the single real failure.
    AUDIO_ENV_TEST_LOCK
        .get_or_init(|| Mutex::new(()))
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
}

fn set_audio_test_env(key: &'static str, value: &str) -> EnvVarGuard {
    let old_value = env::var(key).ok();
    unsafe {
        env::set_var(key, value);
    }
    EnvVarGuard { key, old_value }
}

fn test_microphone_capture_request() -> CaptureRequest {
    CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 512,
        device_preference: "default".to_string(),
        port_audio_label: String::new(),
        native_endpoint_id_hash: String::new(),
        prebuffer_ms: 400,
        prewarm_id: "prewarm-test".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    }
}

fn test_prewarm_session_with_stats(stats: PrewarmStats) -> PrewarmSession {
    let (control_tx, control_rx) = mpsc::channel();
    let join_handle = thread::spawn(move || loop {
        match control_rx.recv() {
            Ok(PrewarmWorkerCommand::Stop) | Err(_) => return stats,
            Ok(PrewarmWorkerCommand::Promote(promotion)) => {
                let _ = promotion.accepted_tx.send(Err(PrewarmPromotionFailure::new(
                    "testWorkerDoesNotPromote",
                    PrewarmPromotionFallback::Abort,
                )));
            }
            Ok(PrewarmWorkerCommand::DemoteToPrewarm(reply_tx)) => {
                let _ = reply_tx.send(CaptureWriterStats {
                    connected: true,
                    eos_written: true,
                    frames_written: 4,
                    bytes_written: 4096,
                    ..CaptureWriterStats::default()
                });
            }
        }
    });
    PrewarmSession {
        prewarm_id: "prewarm-test".to_string(),
        source: "wasapi-prewarm",
        request: test_microphone_capture_request(),
        control_tx,
        wake_event: None,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        buffer: Arc::new(Mutex::new(PrewarmBuffer::new(8))),
        block_size: 512,
        native_endpoint_id_hash: Value::String("endpoint-a".to_string()),
        endpoint_selection: json!({
            "mode": "default",
            "selectedNativeEndpointIdHash": "endpoint-a",
            "usedDefaultEndpoint": true,
        }),
        mix_format_payload: json!({"sampleRate": 48_000, "channels": 2}),
        resampler_payload: json!({
            "sourceSampleRate": 48_000,
            "targetSampleRate": 16_000,
            "sourceChannels": 2,
            "targetChannels": 1,
            "method": "nearest",
        }),
        microphone_channel_selection: Arc::new(Mutex::new(
            MicrophoneChannelSelectionState::default(),
        )),
    }
}

fn test_prewarm_session_with_worker(
    buffer: Arc<Mutex<PrewarmBuffer>>,
    control_tx: Sender<PrewarmWorkerCommand>,
    join_handle: JoinHandle<PrewarmStats>,
) -> PrewarmSession {
    PrewarmSession {
        prewarm_id: "prewarm-test".to_string(),
        source: "wasapi-prewarm",
        request: test_microphone_capture_request(),
        control_tx,
        wake_event: None,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        buffer,
        block_size: 512,
        native_endpoint_id_hash: Value::String("endpoint-a".to_string()),
        endpoint_selection: Value::Null,
        mix_format_payload: Value::Null,
        resampler_payload: Value::Null,
        microphone_channel_selection: Arc::new(Mutex::new(
            MicrophoneChannelSelectionState::default(),
        )),
    }
}

#[test]
fn stdio_request_reader_rejects_oversized_lines() {
    let mut input = io::Cursor::new(vec![b'x'; SIDECAR_JSON_LINE_MAX_BYTES + 1]);
    let mut line = String::new();

    let error = read_json_line_limited(&mut input, &mut line).unwrap_err();

    assert_eq!(error.kind(), io::ErrorKind::InvalidData);
}

#[test]
fn prewarm_handoff_delivers_snapshot_and_marked_tail_exactly_once_in_order() {
    let mut buffer = PrewarmBuffer::new(8);
    buffer.push(vec![0x11]).unwrap();
    buffer.push(vec![0x22]).unwrap();

    let snapshot = buffer.begin_handoff().unwrap();
    buffer.push(vec![0x33]).unwrap();
    buffer.push(vec![0x44]).unwrap();
    buffer.push(vec![0x55]).unwrap();
    let tail = buffer.finish_handoff().unwrap();

    let markers = snapshot
        .into_iter()
        .chain(tail)
        .map(|block| block[0])
        .collect::<Vec<_>>();
    assert_eq!(markers, vec![0x11, 0x22, 0x33, 0x44, 0x55]);
    assert_eq!(buffer.finish_handoff(), Err("prewarmHandoffNotStarted"));
}

#[test]
fn canceled_promotion_cannot_be_accepted_or_begin_a_handoff() {
    let decision = PrewarmPromotionDecision::default();

    assert!(decision.cancel_if_pending());
    assert!(!decision.try_accept());
    assert!(!decision.cancel_if_pending());
}

#[test]
fn accepted_promotion_cannot_fall_back_after_the_ownership_boundary() {
    let decision = PrewarmPromotionDecision::default();

    assert!(decision.try_accept());
    assert!(!decision.cancel_if_pending());
    assert!(!decision.try_accept());
}

#[test]
fn endpoint_resolver_lease_allows_only_one_detached_worker() {
    assert!(!PROMOTION_ENDPOINT_RESOLVER_ACTIVE.load(Ordering::Acquire));
    let first = PromotionEndpointResolverLease::try_acquire()
        .expect("first endpoint resolver should acquire the lease");

    assert!(PROMOTION_ENDPOINT_RESOLVER_ACTIVE.load(Ordering::Acquire));
    assert!(PromotionEndpointResolverLease::try_acquire().is_none());

    drop(first);
    assert!(!PROMOTION_ENDPOINT_RESOLVER_ACTIVE.load(Ordering::Acquire));
    let replacement = PromotionEndpointResolverLease::try_acquire()
        .expect("lease should become available after worker exit");
    drop(replacement);
    assert!(!PROMOTION_ENDPOINT_RESOLVER_ACTIVE.load(Ordering::Acquire));
}

#[test]
fn rejected_promotion_restores_snapshot_and_tail_in_original_order() {
    let mut buffer = PrewarmBuffer::new(8);
    buffer.push(vec![0x11]).unwrap();
    buffer.push(vec![0x22]).unwrap();
    let snapshot = buffer.begin_handoff().unwrap();
    buffer.push(vec![0x33]).unwrap();
    buffer.push(vec![0x44]).unwrap();

    buffer.restore_handoff_snapshot(snapshot);
    let restored = buffer.begin_handoff().unwrap();

    assert_eq!(
        restored
            .into_iter()
            .map(|block| block[0])
            .collect::<Vec<_>>(),
        vec![0x11, 0x22, 0x33, 0x44]
    );
}

#[test]
fn rejected_promotion_restores_only_the_newest_bounded_audio() {
    let mut buffer = PrewarmBuffer::new(4);
    buffer.push(vec![0x11]).unwrap();
    buffer.push(vec![0x22]).unwrap();
    buffer.push(vec![0x33]).unwrap();
    let snapshot = buffer.begin_handoff().unwrap();
    buffer.push(vec![0x44]).unwrap();
    buffer.push(vec![0x55]).unwrap();

    buffer.restore_handoff_snapshot(snapshot);
    let restored = buffer.begin_handoff().unwrap();

    assert_eq!(
        restored
            .into_iter()
            .map(|block| block[0])
            .collect::<Vec<_>>(),
        vec![0x22, 0x33, 0x44, 0x55]
    );
}

#[test]
fn bounded_pipe_write_retries_partial_zero_and_transient_attempts_without_duplication() {
    let input = b"abcdefgh";
    let mut output = Vec::new();
    let mut attempts = 0_u32;

    let written = write_all_with_bounded_retry(
        input,
        Instant::now() + Duration::from_secs(1),
        |remaining| {
            attempts += 1;
            match attempts {
                1 => Ok(0),
                2 => Err(PipeWriteAttemptError::Retry),
                _ => {
                    let count = remaining.len().min(2);
                    output.extend_from_slice(&remaining[..count]);
                    Ok(count)
                }
            }
        },
        || {},
    )
    .unwrap();

    assert_eq!(written, input.len() as u32);
    assert_eq!(output, input);
    assert!(attempts >= 6);
}

#[test]
fn bounded_pipe_write_times_out_instead_of_spinning_forever() {
    let started = Instant::now();
    let error = write_all_with_bounded_retry(
        b"audio",
        started + Duration::from_millis(4),
        |_| Err(PipeWriteAttemptError::Retry),
        || thread::sleep(Duration::from_millis(1)),
    )
    .unwrap_err();

    assert_eq!(error, "audioFramePipeWriteTimeout");
    assert!(started.elapsed() < Duration::from_millis(100));
}

#[test]
fn bounded_pipe_write_preserves_fatal_errors() {
    let error = write_all_with_bounded_retry(
        b"audio",
        Instant::now() + Duration::from_secs(1),
        |_| Err(PipeWriteAttemptError::Fatal("brokenPipe".to_string())),
        || {},
    )
    .unwrap_err();

    assert_eq!(error, "brokenPipe");
}

#[cfg(windows)]
#[test]
fn in_place_prewarm_promotion_requires_matching_live_format() {
    let prewarm = test_microphone_capture_request();
    let mut capture = prewarm.clone();

    assert_eq!(
        validate_prewarm_promotion_format(&prewarm, &capture),
        Ok(())
    );

    capture.sample_rate = 48_000;
    assert_eq!(
        validate_prewarm_promotion_format(&prewarm, &capture),
        Err("prewarmPromotionFormatMismatch")
    );
    capture = prewarm.clone();
    capture.channels = 2;
    assert_eq!(
        validate_prewarm_promotion_format(&prewarm, &capture),
        Err("prewarmPromotionFormatMismatch")
    );
    capture = prewarm.clone();
    capture.block_size = 160;
    assert_eq!(
        validate_prewarm_promotion_format(&prewarm, &capture),
        Err("prewarmPromotionFormatMismatch")
    );
    capture = prewarm.clone();
    capture.capture_kind = "loopback".to_string();
    assert_eq!(
        validate_prewarm_promotion_format(&prewarm, &capture),
        Err("prewarmPromotionCaptureKindMismatch")
    );
}

#[test]
fn in_place_prewarm_promotion_requires_same_actual_endpoint() {
    let endpoint_a = Value::String("endpoint-a".to_string());
    let another_endpoint_a = Value::String("endpoint-a".to_string());
    let endpoint_b = Value::String("endpoint-b".to_string());

    assert_eq!(
        validate_in_place_endpoint_hashes(&endpoint_a, &another_endpoint_a),
        Ok(())
    );
    assert_eq!(
        validate_in_place_endpoint_hashes(&endpoint_a, &endpoint_b),
        Err("prewarmPromotionEndpointMismatch")
    );
    assert_eq!(
        validate_in_place_endpoint_hashes(&Value::Null, &endpoint_b),
        Err("prewarmPromotionEndpointIdentityUnavailable")
    );
    assert_eq!(
        validate_in_place_endpoint_hashes(&endpoint_a, &Value::Null),
        Err("prewarmPromotionEndpointIdentityUnavailable")
    );
}

#[test]
fn promoted_capture_payload_is_explicit_about_reused_wasapi_client() {
    let request = test_microphone_capture_request();
    let mut session = test_prewarm_session_with_stats(PrewarmStats::default());
    let payload = wasapi_promoted_capture_payload(
        "stream-test",
        r"\\.\pipe\scriber-audio-test",
        &request,
        &session,
        PrewarmPromotionAccepted {
            blocks: 4,
            audio_frames: 2_048,
            payload_bytes: 4_096,
        },
    );

    assert_eq!(payload["wasapiClientReused"], true);
    assert_eq!(payload["handoffMode"], IN_PLACE_PREWARM_HANDOFF_MODE);
    assert_eq!(payload["wasapiReadyDeferred"], false);
    assert_eq!(payload["adoptedPrewarm"]["adopted"], true);
    assert_eq!(payload["adoptedPrewarm"]["blocks"], 4);
    assert_eq!(
        payload["adoptedPrewarm"]["handoffMode"],
        IN_PLACE_PREWARM_HANDOFF_MODE
    );
    assert_eq!(
        payload["adoptedPrewarm"]["stop"]["reason"],
        "promotedInPlace"
    );
    let _ = session.stop("testCleanup");
}

#[test]
fn prewarm_promotion_fallback_is_explicit_and_bounded() {
    let mut payload = json!({
        "wasapiClientReused": true,
        "handoffMode": IN_PLACE_PREWARM_HANDOFF_MODE,
    });
    let long_reason = "x".repeat(128);

    patch_wasapi_promotion_fallback(&mut payload, &long_reason);

    assert_eq!(payload["wasapiClientReused"], false);
    assert_eq!(payload["handoffMode"], "replacement-wasapi-client");
    assert_eq!(
        payload["prewarmPromotionFallbackReason"]
            .as_str()
            .map(str::len),
        Some(96)
    );
}

#[test]
fn capture_stop_demotes_promoted_prewarm_in_place() {
    let prewarm = test_prewarm_session_with_stats(PrewarmStats::default());
    let mut state = AudioSidecarState::new();
    state.capture_sessions.insert(
        "stream-demote".to_string(),
        CaptureSession {
            stream_id: "stream-demote".to_string(),
            source: "wasapi-capture",
            worker: CaptureSessionWorker::PromotedPrewarm(Box::new(prewarm)),
            started_at: Instant::now(),
        },
    );

    let response = state.handle_capture_stop(
        "req-demote",
        &json!({"streamId": "stream-demote", "demoteToPrewarm": true}),
        Instant::now(),
    );

    assert_eq!(response["success"], true);
    let payload = &response["payload"];
    assert_eq!(payload["stopped"], true);
    assert_eq!(payload["demotedToPrewarm"], true);
    assert_eq!(payload["prewarmActive"], true);
    assert_eq!(payload["eosWritten"], true);
    let new_prewarm_id = payload["prewarmId"].as_str().unwrap_or_default();
    assert!(!new_prewarm_id.is_empty());
    assert!(state.capture_sessions.is_empty());
    assert!(state.prewarm_sessions.contains_key(new_prewarm_id));
    state.stop_all_sessions("testCleanup");
}

#[test]
fn capture_stop_owns_and_cleans_promoted_prewarm_worker() {
    let promoted_capture = CaptureWriterStats {
        connected: true,
        frames_written: 8,
        prebuffer_frames_written: 3,
        live_frames_written: 5,
        bytes_written: 16_384,
        ..CaptureWriterStats::default()
    };
    let prewarm = test_prewarm_session_with_stats(PrewarmStats {
        promoted_capture: Some(promoted_capture),
        ..PrewarmStats::default()
    });
    let mut capture = CaptureSession {
        stream_id: "stream-promoted".to_string(),
        source: "wasapi-capture",
        worker: CaptureSessionWorker::PromotedPrewarm(Box::new(prewarm)),
        started_at: Instant::now(),
    };

    let stopped = capture.stop("responseAckRollback");

    assert_eq!(stopped["stopped"], true);
    assert_eq!(stopped["reason"], "responseAckRollback");
    assert_eq!(stopped["wasapiClientReused"], true);
    assert_eq!(stopped["handoffMode"], IN_PLACE_PREWARM_HANDOFF_MODE);
    assert_eq!(stopped["connected"], true);
    assert_eq!(stopped["prebufferFramesWritten"], 3);
    assert_eq!(stopped["liveFramesWritten"], 5);
    assert_eq!(stopped["writerError"], Value::Null);
    assert_eq!(stopped["workerStopTimedOut"], false);
    assert!(capture.worker_finished());
}

#[test]
fn promoted_capture_stop_detaches_a_stalled_worker_within_the_bound() {
    let (control_tx, control_rx) = mpsc::channel();
    let (release_tx, release_rx) = mpsc::channel::<()>();
    let join_handle = thread::spawn(move || {
        let _ = control_rx.recv();
        let _ = release_rx.recv();
        PrewarmStats::default()
    });
    let mut session = PrewarmSession {
        prewarm_id: "bounded-stop-test".to_string(),
        source: "wasapi-prewarm",
        request: test_microphone_capture_request(),
        control_tx,
        wake_event: None,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        buffer: Arc::new(Mutex::new(PrewarmBuffer::new(8))),
        block_size: 512,
        native_endpoint_id_hash: Value::String("endpoint-a".to_string()),
        endpoint_selection: Value::Null,
        mix_format_payload: Value::Null,
        resampler_payload: Value::Null,
        microphone_channel_selection: Arc::new(Mutex::new(
            MicrophoneChannelSelectionState::default(),
        )),
    };
    let started = Instant::now();

    let joined = session.join_worker_bounded(Duration::from_millis(5));

    assert!(joined.timed_out);
    assert_eq!(
        joined.stats.error.as_deref(),
        Some("prewarmWorkerStopTimeout")
    );
    assert!(started.elapsed() < Duration::from_millis(50));
    assert!(session.join_handle.is_none());
    let _ = release_tx.send(());
}

#[test]
fn bounded_deferred_handoff_joins_before_returning_the_complete_tail() {
    let buffer = Arc::new(Mutex::new(PrewarmBuffer::new(8)));
    buffer.lock().unwrap().push(vec![0x11]).unwrap();
    let worker_buffer = Arc::clone(&buffer);
    let (control_tx, control_rx) = mpsc::channel();
    let join_handle = thread::spawn(move || {
        assert!(matches!(control_rx.recv(), Ok(PrewarmWorkerCommand::Stop)));
        worker_buffer.lock().unwrap().push(vec![0x22]).unwrap();
        PrewarmStats::default()
    });
    let mut session =
        test_prewarm_session_with_worker(Arc::clone(&buffer), control_tx, join_handle);
    let snapshot = session.begin_handoff().unwrap();

    let (stop, tail) = session
        .stop_and_finish_handoff_bounded("adoptedIntoCapture", Duration::from_millis(100));
    let tail = tail.unwrap();

    assert_eq!(stop["stopped"], true);
    assert_eq!(stop["workerStopTimedOut"], false);
    assert_eq!(stop["handoffTailBlocks"], 1);
    assert_eq!(
        snapshot
            .blocks
            .into_iter()
            .chain(tail)
            .map(|block| block[0])
            .collect::<Vec<_>>(),
        vec![0x11, 0x22]
    );
}

#[test]
fn bounded_deferred_handoff_never_claims_a_tail_from_a_stalled_worker() {
    let buffer = Arc::new(Mutex::new(PrewarmBuffer::new(8)));
    buffer.lock().unwrap().push(vec![0x11]).unwrap();
    let worker_buffer = Arc::clone(&buffer);
    let (control_tx, control_rx) = mpsc::channel();
    let (release_worker_tx, release_worker_rx) = mpsc::channel();
    let (worker_done_tx, worker_done_rx) = mpsc::channel();
    let join_handle = thread::spawn(move || {
        assert!(matches!(control_rx.recv(), Ok(PrewarmWorkerCommand::Stop)));
        release_worker_rx.recv().unwrap();
        worker_buffer.lock().unwrap().push(vec![0x33]).unwrap();
        worker_done_tx.send(()).unwrap();
        PrewarmStats::default()
    });
    let mut session =
        test_prewarm_session_with_worker(Arc::clone(&buffer), control_tx, join_handle);
    let snapshot = session.begin_handoff().unwrap();
    let started = Instant::now();

    let (stop, tail) =
        session.stop_and_finish_handoff_bounded("adoptedIntoCapture", Duration::from_millis(5));

    assert!(started.elapsed() < Duration::from_millis(50));
    assert_eq!(stop["stopped"], false);
    assert_eq!(stop["workerStopTimedOut"], true);
    assert_eq!(tail.unwrap_err(), "prewarmWorkerStopTimeout");
    assert_eq!(snapshot.blocks, vec![vec![0x11]]);

    // The detached worker still owns the handoff marker. Once it exits its
    // late block remains in the tail; the timed-out call did not falsely
    // finalize or replay an incomplete prefix.
    release_worker_tx.send(()).unwrap();
    worker_done_rx.recv_timeout(Duration::from_secs(1)).unwrap();
    assert_eq!(
        buffer.lock().unwrap().finish_handoff().unwrap(),
        vec![vec![0x33]]
    );
}

#[test]
fn prewarm_handoff_tail_is_bounded_and_overflow_fails_closed() {
    let mut buffer = PrewarmBuffer::new(2);
    buffer.push(vec![0x11]).unwrap();
    let snapshot = buffer.begin_handoff_with_limit(Some(2)).unwrap();
    assert_eq!(snapshot, vec![vec![0x11]]);
    buffer.push(vec![0x22, 0x23]).unwrap();

    assert_eq!(buffer.push(vec![0x33]), Err("prewarmHandoffTailOverflow"));
    assert_eq!(buffer.block_count(), 1);
    assert_eq!(buffer.payload_bytes(), 2);
    assert_eq!(buffer.finish_handoff(), Err("prewarmHandoffTailOverflow"));
    assert_eq!(buffer.block_count(), 0);
    assert_eq!(buffer.payload_bytes(), 0);
}

#[test]
fn aborting_prewarm_handoff_releases_tail_without_replaying_it() {
    let mut buffer = PrewarmBuffer::new(4);
    buffer.push(vec![0x11]).unwrap();
    let snapshot = buffer.begin_handoff().unwrap();
    buffer.push(vec![0x22, 0x23]).unwrap();

    assert_eq!(buffer.abort_handoff(), (1, 2));
    assert_eq!(snapshot, vec![vec![0x11]]);
    assert_eq!(buffer.block_count(), 0);
    assert_eq!(buffer.payload_bytes(), 0);
    assert_eq!(buffer.finish_handoff(), Err("prewarmHandoffNotStarted"));
}

#[test]
fn canceled_prewarm_session_stops_worker_and_discards_only_uncommitted_tail() {
    let buffer = Arc::new(Mutex::new(PrewarmBuffer::new(4)));
    buffer.lock().unwrap().push(vec![0x11]).unwrap();
    let (stop_tx, stop_rx) = mpsc::channel();
    let join_handle = thread::spawn(move || {
        let _ = stop_rx.recv();
        PrewarmStats::default()
    });
    let mut session = PrewarmSession {
        prewarm_id: "cancel-test".to_string(),
        source: "test-prewarm",
        request: CaptureRequest {
            block_size: 1,
            ..test_microphone_capture_request()
        },
        control_tx: stop_tx,
        wake_event: None,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        buffer: Arc::clone(&buffer),
        block_size: 1,
        native_endpoint_id_hash: Value::Null,
        endpoint_selection: Value::Null,
        mix_format_payload: Value::Null,
        resampler_payload: Value::Null,
        microphone_channel_selection: Arc::new(Mutex::new(
            MicrophoneChannelSelectionState::default(),
        )),
    };

    let adopted = session.begin_handoff().unwrap();
    buffer.lock().unwrap().push(vec![0x22, 0x23]).unwrap();
    let stopped = session.stop("captureStartFailed");

    assert_eq!(adopted.blocks, vec![vec![0x11]]);
    assert_eq!(stopped["reason"], "captureStartFailed");
    assert_eq!(stopped["discardedHandoffBlocks"], 1);
    assert_eq!(stopped["discardedHandoffPayloadBytes"], 2);
    assert_eq!(buffer.lock().unwrap().block_count(), 0);
}

#[test]
fn sidecar_self_test_reports_protocol_and_frame_contract() {
    let _lock = audio_env_test_lock();
    let _enable_default_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "0");
    let _disable_synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "0");
    let payload = self_test_payload();

    assert_eq!(payload["sidecar"], SIDECAR_NAME);
    assert_eq!(payload["ok"], true);
    assert_eq!(payload["workerVersion"], env!("CARGO_PKG_VERSION"));
    assert_eq!(payload["protocolVersion"], SIDECAR_PROTOCOL_VERSION);
    assert_eq!(payload["capabilities"]["captureAvailable"], true);
    assert_eq!(payload["capabilities"]["prewarmAvailable"], true);
    assert_eq!(
        payload["capabilities"]["syntheticFramePipeEnv"],
        SYNTHETIC_CAPTURE_ENV
    );
    assert_eq!(
        payload["capabilities"]["syntheticSignalEnv"],
        SYNTHETIC_SIGNAL_ENV
    );
    assert_eq!(
        payload["capabilities"]["audioFrameProtocol"]["sampleFormat"],
        "pcm_i16_le"
    );
    assert_eq!(
        payload["capabilities"]["audioPreparation"]["implementations"][0]["id"],
        "wav_pcm16_virtual"
    );
    assert_eq!(
        payload["capabilities"]["audioPreparation"]["implementations"][0]["artifactExposed"],
        false
    );
}

#[test]
fn capture_request_rejects_unknown_audio_preparation_before_capture_start() {
    let payload = json!({
        "sampleRate": 16_000,
        "channels": 1,
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "future-unmeasured-codec",
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 8,
            "maxPcmBytes": 32_000,
        }
    });

    assert_eq!(
        CaptureRequest::from_capture_payload(&payload),
        Err("audioPreparationUnsupportedImplementation")
    );
}

#[test]
fn provider_replay_fixture_exact_end_requires_a_strict_boolean() {
    let request = CaptureRequest::from_capture_payload(&json!({
        "providerReplayFixtureExactEnd": true,
    }))
    .unwrap();

    assert!(request.provider_replay_fixture_exact_end);
    assert_eq!(request.to_payload()["providerReplayFixtureExactEnd"], true);

    for invalid in [json!(null), json!(1), json!("true")] {
        assert_eq!(
            CaptureRequest::from_capture_payload(&json!({
                "providerReplayFixtureExactEnd": invalid,
            })),
            Err("providerReplayFixtureExactEndInvalid")
        );
    }
}

#[test]
fn provider_replay_fixture_exact_end_invalid_type_is_an_invalid_payload() {
    let request = json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": "r-exact-end-invalid",
        "command": "captureStart",
        "payload": {
            "providerReplayFixtureExactEnd": "true",
        },
    });

    let response = handle_sidecar_request(&request.to_string());

    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "invalidPayload");
    assert_eq!(
        response["fallbackReason"],
        "providerReplayFixtureExactEndInvalid"
    );
}

#[test]
fn provider_replay_fixture_exact_end_fails_closed_without_synthetic_capture() {
    let _lock = audio_env_test_lock();
    let _disable_synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "0");
    let _enable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "0");
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.prewarm_id.clear();
    request.provider_replay_fixture_exact_end = true;
    let mut state = AudioSidecarState::new();

    let error = state.start_capture(request).unwrap_err();

    assert_eq!(
        error,
        "provider replay fixture exact end requires synthetic capture"
    );
}

#[cfg(windows)]
#[test]
fn provider_replay_fixture_exact_end_fails_closed_without_loaded_fixture() {
    let _lock = audio_env_test_lock();
    let _synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "1");
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let run_id = Uuid::new_v4().to_string();
    let _run_id = set_audio_test_env(PROVIDER_REPLAY_RUN_ID_ENV, &run_id);
    let _missing_fixture = set_audio_test_env(SYNTHETIC_MIC_PCM_ENV, "");
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.prewarm_id.clear();
    request.provider_replay_fixture_exact_end = true;
    let mut state = AudioSidecarState::new();

    let error = state.start_capture(request).unwrap_err();

    assert_eq!(
        error,
        "provider replay fixture exact end requires a valid microphone PCM fixture"
    );
}

#[test]
fn provider_replay_fixture_exact_end_requires_non_nil_run_id() {
    let _lock = audio_env_test_lock();
    let _synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "1");
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.prewarm_id.clear();
    request.provider_replay_fixture_exact_end = true;

    for invalid_run_id in ["", "not-a-uuid", "00000000-0000-0000-0000-000000000000"] {
        let _run_id = set_audio_test_env(PROVIDER_REPLAY_RUN_ID_ENV, invalid_run_id);
        let mut state = AudioSidecarState::new();
        let error = state.start_capture(request.clone()).unwrap_err();
        assert_eq!(
            error,
            format!(
                "provider replay fixture exact end requires a valid non-nil {PROVIDER_REPLAY_RUN_ID_ENV}"
            )
        );
    }
}

#[test]
fn provider_replay_fixture_exact_end_forbids_prewarm_and_adopted_prebuffer() {
    let _lock = audio_env_test_lock();
    let _synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "1");
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let run_id = Uuid::new_v4().to_string();
    let _run_id = set_audio_test_env(PROVIDER_REPLAY_RUN_ID_ENV, &run_id);
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.provider_replay_fixture_exact_end = true;
    let mut state = AudioSidecarState::new();

    let error = state.start_capture(request.clone()).unwrap_err();
    assert_eq!(
        error,
        "provider replay fixture exact end forbids prewarm and adopted prebuffer"
    );

    request.prewarm_id.clear();
    let error =
        validate_provider_replay_fixture_exact_end_route(&request, true, true).unwrap_err();
    assert_eq!(
        error,
        "provider replay fixture exact end forbids prewarm and adopted prebuffer"
    );
}

#[test]
fn provider_replay_fixture_exact_end_requires_loaded_fixture_and_rounds_blocks_up() {
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.channels = 1;
    request.block_size = 16;
    request.provider_replay_fixture_exact_end = true;

    assert!(provider_replay_fixture_live_block_count(&request, None)
        .unwrap_err()
        .contains("valid microphone PCM fixture"));
    assert_eq!(
        provider_replay_fixture_live_block_count(&request, Some(&[0_u8; 40])).unwrap(),
        Some(2)
    );

    request.provider_replay_fixture_exact_end = false;
    assert_eq!(
        provider_replay_fixture_live_block_count(&request, None).unwrap(),
        None
    );
}

#[test]
fn capture_request_requires_shell_artifact_lease_for_production_wav() {
    let lease_id = Uuid::new_v4().simple().to_string();
    let path = env::temp_dir().join(format!("{lease_id}.wav"));
    let mut payload = json!({
        "sampleRate": 16_000,
        "channels": 1,
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_file_v1",
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 8,
            "maxPcmBytes": 32_000,
        },
    });
    assert_eq!(
        CaptureRequest::from_capture_payload(&payload),
        Err("audioPreparationArtifactLeaseMissing")
    );

    payload["artifactLease"] = json!({
        "schemaVersion": "1",
        "leaseId": lease_id,
        "path": path,
    });
    let request = CaptureRequest::from_capture_payload(&payload).unwrap();
    assert_eq!(
        request
            .audio_preparation
            .as_ref()
            .map(|plan| plan.implementation),
        Some(EncoderImplementation::WavPcm16FileV1)
    );
    assert_eq!(
        request.artifact_target.as_ref().map(|target| &target.path),
        Some(&path)
    );
}

#[test]
fn capture_writer_produces_real_wav_artifact_summary() {
    let lease_id = Uuid::new_v4().simple().to_string();
    let path = env::temp_dir().join(format!("{lease_id}.wav"));
    let payload = json!({
        "sampleRate": 16_000,
        "channels": 1,
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_file_v1",
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 8,
            "maxPcmBytes": 32_000,
        },
        "artifactLease": {
            "schemaVersion": "1",
            "leaseId": lease_id,
            "path": path,
        },
    });
    let request = CaptureRequest::from_capture_payload(&payload).unwrap();
    let mut stats = CaptureWriterStats::default();
    stats.start_audio_preparation(&request);
    stats.submit_audio_preparation(Arc::new(vec![1_u8, 2, 3, 4]));
    stats.finish_audio_preparation(true);

    let summary = stats.audio_preparation_result.unwrap();
    assert_eq!(summary["state"], "ready");
    assert_eq!(summary["artifactExposed"], true);
    assert_eq!(summary["artifact"]["leaseId"], lease_id);
    assert_eq!(summary["artifact"]["byteLength"], 48);
    assert_eq!(std::fs::read(&path).unwrap()[44..], [1, 2, 3, 4]);
    std::fs::remove_file(path).unwrap();
}

#[test]
fn sidecar_ping_uses_newline_safe_json_contract() {
    let request = json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": "r1",
        "command": "ping",
        "payload": {}
    });

    let response = handle_sidecar_request(&request.to_string());

    assert_eq!(response["success"], true);
    assert_eq!(response["requestId"], "r1");
    assert_eq!(response["payload"]["pong"], true);
}

#[cfg(windows)]
#[test]
fn synthetic_meeting_capture_relays_raw_system_and_aec_clean_frames() {
    check_synthetic_meeting_frames(true);
}

#[cfg(windows)]
#[test]
fn synthetic_meeting_capture_without_enhancement_preserves_identical_mic_tracks() {
    check_synthetic_meeting_frames(false);
}

#[cfg(windows)]
fn check_synthetic_meeting_frames(aec_enabled: bool) {
    let _lock = audio_env_test_lock();
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let _enable_synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "1");
    let _enable_signal = set_audio_test_env(SYNTHETIC_SIGNAL_ENV, "1");
    let mut state = AudioSidecarState::new();
    let request = json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": "meeting-start",
        "command": "meetingCaptureStart",
        "payload": {"aecEnabled": aec_enabled, "aecDelayMs": 80}
    });
    // The enhanced relay runs LocalVQE, but this test checks the transport
    // contract and startup order, not inference throughput under load.
    MEETING_PIPE_FIXTURE.set(Some(Arc::new(MeetingPipeFixture::default())));
    let response = state.handle_sidecar_request(&request.to_string());
    MEETING_PIPE_FIXTURE.set(None);
    assert_eq!(response["success"], true, "{response}");
    assert_eq!(response["payload"]["aecActive"], aec_enabled);
    let sources = response["payload"]["sources"].as_array().unwrap();
    assert_eq!(sources.len(), 3);
    let (ready_tx, ready_rx) = mpsc::channel();
    let readers: Vec<_> = sources
        .iter()
        .enumerate()
        .map(|(index, source)| {
            let path = source["framePipe"].as_str().unwrap().to_string();
            let ready = ready_tx.clone();
            thread::spawn(move || {
                // Start already created every server instance. Surface an
                // open/read error directly instead of retrying it forever.
                let read = || -> io::Result<Vec<_>> {
                    let mut file = std::fs::File::open(&path)?;
                    let mut frames = Vec::new();
                    loop {
                        let mut header = [0u8; AUDIO_FRAME_HEADER_LEN];
                        file.read_exact(&mut header)?;
                        let decoded =
                            AudioFrameHeader::decode(&header).map_err(io::Error::other)?;
                        let mut payload = vec![0u8; decoded.payload_len as usize];
                        file.read_exact(&mut payload)?;
                        let peak = payload
                            .chunks_exact(2)
                            .map(|sample| {
                                i16::from_le_bytes([sample[0], sample[1]]).unsigned_abs()
                            })
                            .max()
                            .unwrap_or(0);
                        frames.push((decoded, payload, peak));
                        if decoded.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0 {
                            if frames.len() <= 8 {
                                return Err(io::Error::other(
                                    "Meeting pipe ended before eight data frames",
                                ));
                            }
                            break;
                        }
                        if frames.len() <= 8 {
                            let _ = ready.send(Ok(index));
                        }
                    }
                    Ok(frames)
                };
                let result = read();
                if let Err(error) = &result {
                    let _ = ready.send(Err(format!("{path}: {error}")));
                }
                result
            })
        })
        .collect();
    let capture_id = response["payload"]["meetingCaptureId"].as_str().unwrap();
    drop(ready_tx);
    let mut counts = [0; 3];
    while counts.iter().any(|count| *count < 8) {
        match ready_rx.recv_timeout(Duration::from_secs(30)) {
            Ok(Ok(index)) => counts[index] += 1,
            result => {
                let stopped = state.stop_meeting_capture(capture_id, "testFailureCleanup");
                panic!("Meeting reader failed or stalled: {result:?}; counts={counts:?}; stopped={stopped}");
            }
        }
    }
    let stopped = state.stop_meeting_capture(capture_id, "meetingCaptureStop");
    assert_eq!(stopped["stopped"], true);
    assert_eq!(stopped["relay"]["relayError"], Value::Null, "{stopped}");
    let mut received = Vec::new();
    for reader in readers {
        let frames = reader.join().unwrap().unwrap();
        assert!(frames.len() >= 9);
        let (terminal, terminal_bytes, _) = frames.last().unwrap();
        assert!(terminal_bytes.is_empty());
        assert_eq!(terminal.frame_count, 0);
        assert_ne!(terminal.flags & AUDIO_FRAME_FLAG_END_OF_STREAM, 0);
        assert_eq!(terminal.sequence, (frames.len() - 1) as u64);
        assert_eq!(
            stopped["relay"]["framesProcessed"],
            (frames.len() - 1) as u64
        );
        for (sequence, (header, payload, _)) in frames[..frames.len() - 1].iter().enumerate() {
            assert_eq!(header.sequence, sequence as u64);
            assert_eq!(header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM, 0);
            assert_eq!(header.frame_count, 160);
            assert_eq!(payload.len(), 320);
        }
        assert!(
            frames.iter().any(|(_, _, peak)| *peak > 0),
            "synthetic Meeting source must carry a signal"
        );
        received.push(frames);
    }
    assert!(received
        .windows(2)
        .all(|pair| pair[0].len() == pair[1].len()));
    let forwarded: usize = received
        .iter()
        .flatten()
        .map(|(_, pcm, _)| AUDIO_FRAME_HEADER_LEN + pcm.len())
        .sum();
    assert_eq!(stopped["relay"]["bytesForwarded"], forwarded as u64);
    if !aec_enabled {
        assert_eq!(received[0], received[2]);
    }
    for frame_index in 0..received[0].len() {
        assert!(received.windows(2).all(|pair| {
            pair[0][frame_index].0.sequence == pair[1][frame_index].0.sequence
                && pair[0][frame_index].0.timestamp_micros
                    == pair[1][frame_index].0.timestamp_micros
        }));
    }
    assert!(stopped["relay"]["aecMetrics"].is_object());
    assert_eq!(
        stopped["relay"]["aecMetrics"]["measurement"],
        "render-active-raw-to-clean-energy-ratio"
    );
}

#[test]
fn meeting_relay_stats_report_measurable_render_active_attenuation() {
    let stats = MeetingRelayStats {
        frames_processed: 100,
        bytes_forwarded: 1_000,
        aec_render_active_frames: 25,
        aec_render_energy: 50_000.0,
        aec_raw_mic_energy: 10_000.0,
        aec_clean_mic_energy: 1_000.0,
        error: None,
        ..Default::default()
    };
    let metrics = stats.aec_metrics(true);
    assert_eq!(metrics["renderActiveFrames"], 25);
    assert_eq!(metrics["renderActiveDurationMs"], 250);
    assert_eq!(metrics["echoReductionDb"], 10.0);
}

#[test]
fn meeting_alignment_preserves_large_source_start_skew() {
    assert_eq!(
        meeting_alignment_action(Some(0), Some(250_000)),
        Some(MeetingAlignmentAction::MicrophoneOnly)
    );
    assert_eq!(
        meeting_alignment_action(Some(250_000), Some(0)),
        Some(MeetingAlignmentAction::SystemOnly)
    );
    assert_eq!(
        meeting_alignment_action(Some(250_000), Some(254_000)),
        Some(MeetingAlignmentAction::Pair)
    );
}

#[cfg(windows)]
#[test]
fn meeting_relay_pcm_scratch_buffers_keep_their_allocations() {
    let mut source: [i16; MEETING_AEC_FRAME_SAMPLES] =
        std::array::from_fn(|i| (i as i16).wrapping_mul(317));
    source[..3].fill(i16::MIN);
    source[3..6].fill(i16::MAX);
    source[6..9].copy_from_slice(&[-3, 0, 1]);
    let expected: Vec<i16> = source
        .chunks_exact(3)
        .map(|group| (group.iter().copied().map(i32::from).sum::<i32>() / 3) as i16)
        .collect();
    let bytes: Vec<u8> = source.into_iter().flat_map(i16::to_le_bytes).collect();
    let header =
        AudioFrameHeader::new(960, 42, 420_000, 480, 1, AUDIO_FRAME_FLAG_PREBUFFER).unwrap();
    let packet = audio_frame_pipe::encode_audio_frame(&header, &bytes).unwrap();
    let mut input = [0; MEETING_SOURCE_BYTES];
    let address = input.as_ptr();
    for _ in 0..10_000 {
        let mut reader = packet.as_slice();
        let received = read_meeting_frame_into(&mut input, |dst| {
            if dst.len() == MEETING_SOURCE_BYTES {
                assert_eq!(dst.as_ptr(), address);
            }
            reader.read_exact(dst).map_err(|error| error.to_string())
        })
        .unwrap();
        assert!(reader.is_empty());
        assert_eq!(received, header);
        let downsampled = downsample_meeting_frame(Some(&received), &input).unwrap();
        assert_eq!(downsampled.as_slice(), expected.as_slice());
    }
    assert_eq!(
        downsample_meeting_frame(None, &input).unwrap(),
        [0; MEETING_OUTPUT_SAMPLES]
    );
    assert_eq!(
        input.as_slice(),
        bytes.as_slice(),
        "padding must preserve lookahead"
    );
}

#[cfg(windows)]
#[test]
fn meeting_input_never_reuses_previous_pcm_for_eos_or_malformed_frames() {
    let mut input = [0xab; MEETING_SOURCE_BYTES];
    let eos = AudioFrameHeader::new(0, 1, 10_000, 0, 1, AUDIO_FRAME_FLAG_END_OF_STREAM).unwrap();
    let received = read_meeting_frame_into(&mut input, |dst| {
        dst.copy_from_slice(&eos.encode().unwrap());
        Ok(())
    })
    .unwrap();
    assert_eq!(received, eos);
    assert_eq!(input, [0xab; MEETING_SOURCE_BYTES]);

    let short = AudioFrameHeader::new(2, 1, 10_000, 1, 1, 0).unwrap();
    let packet = audio_frame_pipe::encode_audio_frame(&short, &[1, 2]).unwrap();
    let mut reader = packet.as_slice();
    let received = read_meeting_frame_into(&mut input, |dst| {
        reader.read_exact(dst).map_err(|error| error.to_string())
    })
    .unwrap();
    assert!(reader.is_empty());
    assert!(downsample_meeting_frame(Some(&received), &input).is_err());
    let oversized = AudioFrameHeader::new(962, 1, 10_000, 481, 1, 0).unwrap();
    assert!(read_meeting_frame_into(&mut input, |dst| {
        dst.copy_from_slice(&oversized.encode().unwrap());
        Ok(())
    })
    .is_err());

    let error = read_meeting_frame_into(&mut input, |dst| {
        if dst.len() == AUDIO_FRAME_HEADER_LEN {
            dst.copy_from_slice(&short.encode().unwrap());
            return Ok(());
        }
        Err("meetingRelayStopped".into())
    })
    .unwrap_err();
    assert_eq!(error, "meetingRelayStopped");
}

#[cfg(windows)]
#[test]
fn meeting_output_writes_the_exact_protocol_frame_once_and_retries_only_the_remainder() {
    let header =
        AudioFrameHeader::new(320, 17, 170_000, 160, 1, AUDIO_FRAME_FLAG_PREBUFFER).unwrap();
    let prefix = header.encode().unwrap();
    let samples: [i16; MEETING_OUTPUT_SAMPLES] =
        std::array::from_fn(|i| (i as i16).wrapping_mul(-1001));
    let pcm: Vec<u8> = samples.into_iter().flat_map(i16::to_le_bytes).collect();
    let expected = audio_frame_pipe::encode_audio_frame(&header, &pcm).unwrap();
    let mut calls = 0;
    let written = write_meeting_frame(&prefix, &samples, |bytes| {
        calls += 1;
        assert_eq!(bytes, expected.as_slice());
        Ok(bytes.len() as u32)
    })
    .unwrap();
    assert_eq!((calls, written), (1, 356));

    let mut actual = Vec::new();
    let mut attempts = 0;
    let written = write_meeting_frame(&prefix, &samples, |bytes| {
        write_all_with_bounded_retry(
            bytes,
            Instant::now() + FRAME_PIPE_WRITE_TIMEOUT,
            |remaining| {
                attempts += 1;
                if attempts == 2 {
                    return Err(PipeWriteAttemptError::Retry);
                }
                let count = remaining.len().min(29);
                actual.extend_from_slice(&remaining[..count]);
                Ok(count)
            },
            || {},
        )
    })
    .unwrap();
    assert_eq!(actual, expected);
    assert_eq!(written, 356);
    let error = write_meeting_frame(&prefix, &samples, |_| Err("brokenPipe".into())).unwrap_err();
    assert_eq!(error, "brokenPipe");
    assert!(
        write_meeting_frame(&prefix, &samples[..159], |_| panic!("invalid PCM was sent")).is_err()
    );
}

#[cfg(windows)]
#[test]
fn wasapi_loopback_initialize_changes_flags_not_periodicity() {
    let microphone = wasapi_shared_initialize_args("microphone");
    let loopback = wasapi_shared_initialize_args("loopback");
    assert_eq!(microphone.periodicity_100ns, 0);
    assert_eq!(loopback.periodicity_100ns, 0);
    assert_eq!(
        microphone.buffer_duration_100ns,
        loopback.buffer_duration_100ns
    );
    assert_eq!(microphone.stream_flags, 0);
    assert_eq!(loopback.stream_flags, AUDCLNT_STREAMFLAGS_LOOPBACK);
}

#[cfg(windows)]
#[test]
fn frame_pipe_connect_wait_has_a_hard_deadline() {
    let pipe_path = format!(
        r"\\.\pipe\scriber-audio-connect-timeout-{}",
        Uuid::new_v4().simple()
    );
    let handle = create_frame_pipe(&pipe_path).expect("test frame pipe should be created");
    let (_stop_tx, stop_rx) = mpsc::channel::<()>();
    let started = Instant::now();

    let error = wait_for_pipe_client_with_timeout(
        handle,
        &stop_rx,
        Duration::from_millis(40),
        FramePipePostConnectMode::PreserveNonBlocking,
    )
    .expect_err("a frame pipe without a client must time out");

    unsafe {
        CloseHandle(handle);
    }
    assert!(error.contains("did not connect within 40 ms"));
    assert!(started.elapsed() < Duration::from_millis(500));
}

#[cfg(windows)]
fn connect_test_frame_pipe(post_connect_mode: FramePipePostConnectMode) {
    use std::{fs::OpenOptions, sync::mpsc, thread};

    let pipe_path = format!(
        r"\\.\pipe\scriber-audio-connect-mode-{}",
        Uuid::new_v4().simple()
    );
    let handle = create_frame_pipe(&pipe_path).expect("test frame pipe should be created");
    let client_path = pipe_path.clone();
    let (connected_tx, connected_rx) = mpsc::sync_channel(1);
    let (release_tx, release_rx) = mpsc::sync_channel(1);
    let client = thread::spawn(move || {
        let file = OpenOptions::new()
            .read(true)
            .open(client_path)
            .expect("test client should connect");
        connected_tx.send(()).unwrap();
        let _ = release_rx.recv_timeout(Duration::from_secs(1));
        drop(file);
    });
    let (_stop_tx, stop_rx) = mpsc::channel::<()>();

    wait_for_pipe_client_with_timeout(
        handle,
        &stop_rx,
        Duration::from_secs(1),
        post_connect_mode,
    )
    .expect("connected frame pipe should finish in its requested mode");
    connected_rx
        .recv_timeout(Duration::from_secs(1))
        .expect("client should report its connection");

    let _ = release_tx.send(());
    client.join().unwrap();
    unsafe {
        DisconnectNamedPipe(handle);
        CloseHandle(handle);
    }
}

#[cfg(windows)]
#[test]
fn live_frame_pipe_preserves_nonblocking_writes_after_connect() {
    let mode = FramePipePostConnectMode::PreserveNonBlocking;
    assert_eq!(frame_pipe_wait_mode_update(mode), None);
    connect_test_frame_pipe(mode);
}

#[cfg(windows)]
#[test]
fn meeting_output_pipe_switches_to_blocking_mode_after_connect() {
    let mode = FramePipePostConnectMode::SwitchToBlocking;
    assert_eq!(frame_pipe_wait_mode_update(mode), Some(PIPE_WAIT));
    connect_test_frame_pipe(mode);
}

#[test]
fn loopback_silence_deadline_keeps_ten_ms_cadence() {
    let start = Instant::now();
    let interval = Duration::from_millis(10);
    assert_eq!(
        advance_loopback_frame_deadline(start + interval, start + interval, interval),
        start + Duration::from_millis(20)
    );
}

#[test]
fn loopback_silence_deadline_drops_large_catch_up_bursts() {
    let start = Instant::now();
    let interval = Duration::from_millis(10);
    let now = start + Duration::from_millis(100);
    assert_eq!(
        advance_loopback_frame_deadline(start + interval, now, interval),
        now + interval
    );
}

#[test]
fn sidecar_capture_start_returns_explicit_unavailable_payload() {
    let _lock = audio_env_test_lock();
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let _disable_synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "0");
    let request = json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": "r-capture",
        "command": "captureStart",
        "payload": {
            "sampleRate": 999_999,
            "channels": 99,
            "blockSize": 999_999,
            "devicePreference": "default-capture-device-with-a-longer-than-needed-label",
            "prebufferMs": 999_999,
        }
    });

    let response = handle_sidecar_request(&request.to_string());

    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "audioCaptureUnavailable");
    assert_eq!(
        response["payload"]["requestedFormat"]["sampleRate"],
        192_000
    );
    assert_eq!(response["payload"]["requestedFormat"]["channels"], 16);
    assert_eq!(response["payload"]["requestedFormat"]["blockSize"], 16_384);
    assert!(response["payload"]["requestedFormat"]["devicePreference"]
        .as_str()
        .unwrap()
        .starts_with("default-capture-device"));
    assert_eq!(response["payload"]["requestedFormat"]["prebufferMs"], 6_000);
    assert_eq!(
        response["payload"]["audioFrameProtocol"]["version"],
        AUDIO_FRAME_VERSION
    );
    assert_eq!(
        response["payload"]["requestedFormat"]["nativeEndpointIdHash"],
        ""
    );
}

#[test]
fn sidecar_prewarm_start_returns_explicit_unavailable_payload() {
    let _lock = audio_env_test_lock();
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let _disable_synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "0");
    let request = json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": "r-prewarm",
        "command": "prewarmStart",
        "payload": {
            "sampleRate": 999_999,
            "channels": 99,
            "blockSize": 999_999,
            "devicePreference": "default",
            "prebufferMs": 999_999,
        }
    });

    let response = handle_sidecar_request(&request.to_string());

    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "audioPrewarmUnavailable");
    assert_eq!(
        response["payload"]["requestedFormat"]["sampleRate"],
        192_000
    );
    assert_eq!(response["payload"]["requestedFormat"]["channels"], 16);
    assert_eq!(response["payload"]["requestedFormat"]["prebufferMs"], 6_000);
    assert_eq!(response["payload"]["prewarmAvailable"], false);
    assert_eq!(response["payload"]["wasapiPrewarmAvailable"], false);
}

#[test]
fn sidecar_prewarm_status_without_active_session_is_successful() {
    let request = json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": "r-prewarm-status",
        "command": "prewarmStatus",
        "payload": {
            "prewarmId": "missing-prewarm"
        }
    });

    let response = handle_sidecar_request(&request.to_string());

    assert_eq!(response["requestId"], "r-prewarm-status");
    assert_eq!(response["success"], true);
    assert_eq!(response["payload"]["active"], false);
    assert_eq!(response["payload"]["prewarmId"], "missing-prewarm");
    assert_eq!(response["payload"]["reason"], "noActivePrewarm");
}

#[test]
fn synthetic_prewarm_status_reports_frames_without_retained_audio() {
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 0,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let (mut session, _) = start_synthetic_prewarm_impl(request).unwrap();
    let status = session.status();
    session.stop("test");

    assert_eq!(status["active"], true);
    assert_eq!(status["bufferedBlocks"], 0);
    assert_eq!(status["bufferedPayloadBytes"], 0);
    assert!(status["totalBlocksObserved"].as_u64().unwrap() > 0);
    assert_eq!(
        status["totalAudioFramesObserved"].as_u64().unwrap(),
        status["totalBlocksObserved"].as_u64().unwrap() * 16,
    );
    assert!(status["lastAudioFrameAgoMs"].as_u64().is_some());
}

#[test]
fn synthetic_prewarm_session_reports_stop_health() {
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 4,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };

    let (mut session, payload) = start_synthetic_prewarm_impl(request).unwrap();
    let stop = session.stop("test");

    assert_eq!(payload["prewarmAvailable"], true);
    assert_eq!(payload["syntheticPrewarm"], true);
    assert_eq!(payload["wasapiPrewarm"], false);
    assert_eq!(payload["prebufferFrameTarget"], 4);
    assert_eq!(stop["stopped"], true);
    assert_eq!(stop["reason"], "test");
    assert_eq!(stop["source"], "synthetic-prewarm");
    assert!(stop["totalBlocksObserved"].as_u64().unwrap_or_default() > 0);
    assert!(stop["bufferedBlocks"].as_u64().unwrap_or_default() <= 4);
    assert!(stop["sidecarUptimeMs"].as_u64().is_some());
}

#[test]
fn deferred_prewarm_stop_reports_adopted_handoff_reason() {
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 4,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };

    let (session, _) = start_synthetic_prewarm_impl(request).unwrap();
    let mut deferred_session = Some(session);
    let stop = stop_deferred_prewarm_session(&mut deferred_session, "adoptedIntoCapture")
        .expect("deferred prewarm stop payload");

    assert!(deferred_session.is_none());
    assert_eq!(stop["stopped"], true);
    assert_eq!(stop["reason"], "adoptedIntoCapture");
    assert_eq!(stop["source"], "synthetic-prewarm");
    assert_eq!(stop["workerStopTimedOut"], false);
    assert!(stop["totalBlocksObserved"].as_u64().unwrap_or_default() > 0);
}

#[test]
fn sidecar_rejects_protocol_mismatch_before_command_dispatch() {
    let request = json!({
        "protocolVersion": "2",
        "requestId": "r-bad-version",
        "command": "ping",
        "payload": {}
    });

    let response = handle_sidecar_request(&request.to_string());

    assert_eq!(response["success"], false);
    assert_eq!(response["errorCode"], "protocolVersionMismatch");
}

#[test]
fn capture_request_clamps_low_values_away_from_invalid_audio_contracts() {
    let payload = json!({
        "sampleRate": 0,
        "channels": 0,
        "blockSize": 0,
        "devicePreference": "",
        "prebufferMs": 0,
    });

    let request = CaptureRequest::from_payload(&payload);

    assert_eq!(request.sample_rate, 8_000);
    assert_eq!(request.channels, 1);
    assert_eq!(request.block_size, 16);
    assert_eq!(request.device_preference, "default");
}

#[test]
fn requested_prebuffer_frame_count_rounds_up_to_whole_blocks() {
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 512,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 400,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };

    assert_eq!(requested_prebuffer_frame_count(&request), 13);

    let mut disabled = request.clone();
    disabled.prebuffer_ms = 0;
    assert_eq!(requested_prebuffer_frame_count(&disabled), 0);
}

#[test]
fn endpoint_selection_payload_redacts_requested_selection() {
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 512,
        device_preference: "7".to_string(),
        port_audio_label: "Dock Mic, Windows WASAPI".to_string(),
        native_endpoint_id_hash: "endpoint-hash".to_string(),
        prebuffer_ms: 0,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };

    let payload = endpoint_selection_payload(
        &request,
        Value::String("endpoint-hash".to_string()),
        "nativeEndpointHash",
        false,
        Value::Null,
    );

    assert_eq!(payload["requestedDevicePreference"], "7");
    assert_eq!(
        payload["requestedPortAudioLabel"],
        "Dock Mic, Windows WASAPI"
    );
    assert_eq!(payload["requestedNativeEndpointIdHash"], "endpoint-hash");
    assert_eq!(payload["selectedNativeEndpointIdHash"], "endpoint-hash");
    assert_eq!(payload["usedDefaultEndpoint"], false);
}

#[test]
fn default_prewarm_handoff_rejects_endpoint_a_to_b_switch() {
    let prewarm_endpoint = Value::String("default-endpoint-a".to_string());
    let replacement_endpoint = Value::String("default-endpoint-b".to_string());

    assert_eq!(
        validate_prewarm_endpoint_continuity(&prewarm_endpoint, &replacement_endpoint),
        Err("prewarmEndpointChangedDuringHandoff".to_string())
    );
}

#[test]
fn default_prewarm_handoff_accepts_same_opened_endpoint() {
    let prewarm_endpoint = Value::String("default-endpoint-a".to_string());
    let replacement_endpoint = Value::String("default-endpoint-a".to_string());

    assert_eq!(
        validate_prewarm_endpoint_continuity(&prewarm_endpoint, &replacement_endpoint),
        Ok(())
    );
}

#[test]
fn synthetic_capture_env_flag_is_explicit_opt_in() {
    assert!(!env_flag_enabled(None));
    assert!(!env_flag_enabled(Some("")));
    assert!(!env_flag_enabled(Some("false")));
    assert!(env_flag_enabled(Some("1")));
    assert!(env_flag_enabled(Some("enabled")));
}

#[test]
fn synthetic_pcm_fixture_plays_once_then_becomes_silence() {
    let request = CaptureRequest {
        sample_rate: 48_000,
        channels: 1,
        block_size: 4,
        device_preference: "default".to_string(),
        port_audio_label: String::new(),
        native_endpoint_id_hash: String::new(),
        prebuffer_ms: 0,
        prewarm_id: String::new(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let fixture: Vec<u8> = (1_u8..=12).collect();

    assert_eq!(
        synthetic_frame_payload(&request, 0, Some(&fixture)),
        fixture[..8]
    );
    assert_eq!(
        synthetic_frame_payload(&request, 1, Some(&fixture)),
        vec![9, 10, 11, 12, 0, 0, 0, 0]
    );
    assert_eq!(
        synthetic_frame_payload(&request, 2, Some(&fixture)),
        vec![0; 8]
    );
}

#[test]
fn synthetic_pcm_fixture_length_validation_is_bounded_and_sample_aligned() {
    assert!(validate_synthetic_pcm_fixture_len(SYNTHETIC_MIC_PCM_ENV, 2).is_ok());
    assert!(validate_synthetic_pcm_fixture_len(SYNTHETIC_MIC_PCM_ENV, 0)
        .unwrap_err()
        .contains("must not be empty"));
    assert!(validate_synthetic_pcm_fixture_len(SYNTHETIC_MIC_PCM_ENV, 3)
        .unwrap_err()
        .contains("signed 16-bit PCM"));
    assert!(validate_synthetic_pcm_fixture_len(
        SYNTHETIC_MIC_PCM_ENV,
        SYNTHETIC_PCM_MAX_BYTES + 2,
    )
    .unwrap_err()
    .contains("bounded synthetic PCM size"));
}

#[test]
fn synthetic_pcm_fixture_loader_is_microphone_only_and_redacts_its_path() {
    let _lock = audio_env_test_lock();
    let path = env::temp_dir().join(format!(
        "scriber-synthetic-mic-{}.s16le",
        Uuid::new_v4().simple()
    ));
    std::fs::write(&path, [1_u8, 0, 2, 0]).unwrap();
    let path_text = path.to_string_lossy().to_string();
    let _fixture = set_audio_test_env(SYNTHETIC_MIC_PCM_ENV, &path_text);
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.channels = 1;
    request.block_size = 480;

    let microphone = load_synthetic_pcm_fixture(&request).unwrap();
    assert_eq!(microphone, Some(vec![1, 0, 2, 0]));

    request.capture_kind = "loopback".to_string();
    assert_eq!(load_synthetic_pcm_fixture(&request).unwrap(), None);

    request.capture_kind = "microphone".to_string();
    request.sample_rate = 16_000;
    let error = load_synthetic_pcm_fixture(&request).unwrap_err();
    assert!(error.contains("requires 48000 Hz mono capture"));
    assert!(!error.contains(&path_text));

    std::fs::remove_file(path).unwrap();
}

#[test]
fn synthetic_live_mic_pcm_fixture_accepts_only_16000_hz_mono() {
    let _lock = audio_env_test_lock();
    let path = env::temp_dir().join(format!(
        "scriber-synthetic-live-mic-{}.s16le",
        Uuid::new_v4().simple()
    ));
    std::fs::write(&path, [1_u8, 0, 2, 0]).unwrap();
    let path_text = path.to_string_lossy().to_string();
    let _fixture = set_audio_test_env(SYNTHETIC_LIVE_MIC_PCM_ENV, &path_text);
    let mut request = test_microphone_capture_request();
    request.sample_rate = 16_000;
    request.channels = 1;
    request.block_size = 160;

    let microphone = load_synthetic_pcm_fixture(&request).unwrap();
    assert_eq!(microphone, Some(vec![1, 0, 2, 0]));

    request.sample_rate = 48_000;
    let error = load_synthetic_pcm_fixture(&request).unwrap_err();
    assert!(error.contains("requires 16000 Hz mono capture"));
    assert!(!error.contains(&path_text));

    std::fs::remove_file(path).unwrap();
}

#[test]
fn synthetic_pcm_fixture_loader_rejects_relative_paths_without_disclosure() {
    let _lock = audio_env_test_lock();
    let private_relative_path = "private-fixtures\\meeting-microphone.s16le";
    let _fixture = set_audio_test_env(SYNTHETIC_MIC_PCM_ENV, private_relative_path);
    let mut request = test_microphone_capture_request();
    request.sample_rate = 48_000;
    request.channels = 1;

    let error = load_synthetic_pcm_fixture(&request).unwrap_err();

    assert!(error.contains("must be an absolute path"));
    assert!(!error.contains(private_relative_path));
}

#[test]
fn wasapi_capture_is_enabled_by_default_unless_disabled() {
    let _lock = audio_env_test_lock();
    let _enable_default_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "0");
    let _disable_synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "0");
    assert!(!env_flag_enabled(Some("off")));
    assert!(env_flag_enabled(Some("true")));
    assert!(env_flag_enabled(Some("on")));
    assert!(wasapi_capture_enabled());
}

#[cfg(windows)]
#[test]
fn wasapi_converter_downmixes_resamples_and_chunks_to_pcm_i16() {
    let source = WasapiMixFormat {
        format_tag: WAVE_FORMAT_IEEE_FLOAT_TAG,
        channels: 1,
        sample_rate: 48_000,
        average_bytes_per_second: 192_000,
        block_align: 4,
        bits_per_sample: 32,
        extra_size: 0,
        sample_format: WasapiSampleFormat::Float32,
    };
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 4,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 0,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let samples = [
        0.0_f32, 0.1, 0.2, 0.3, 0.4, 0.5, -0.5, -0.4, -0.3, -0.2, -0.1, 0.0,
    ];
    let mut bytes = Vec::new();
    for sample in samples {
        bytes.extend_from_slice(&sample.to_le_bytes());
    }
    let mut converter = WasapiPcmConverter::new(source, &request);

    let blocks = converter
        .push_packet(bytes.as_ptr(), samples.len() as u32, false)
        .unwrap();

    assert_eq!(blocks.len(), 1);
    assert_eq!(blocks[0].len(), 8);
}

#[cfg(windows)]
fn stereo_float_mix_format(sample_rate: u32) -> WasapiMixFormat {
    WasapiMixFormat {
        format_tag: WAVE_FORMAT_IEEE_FLOAT_TAG,
        channels: 2,
        sample_rate,
        average_bytes_per_second: sample_rate * 8,
        block_align: 8,
        bits_per_sample: 32,
        extra_size: 0,
        sample_format: WasapiSampleFormat::Float32,
    }
}

#[cfg(windows)]
fn mono_capture_request(capture_kind: &str, block_size: u32) -> CaptureRequest {
    CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 0,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: capture_kind.to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    }
}

#[cfg(windows)]
fn stereo_float_bytes(frames: &[[f32; 2]]) -> Vec<u8> {
    frames
        .iter()
        .flat_map(|frame| frame.iter().flat_map(|sample| sample.to_le_bytes()))
        .collect()
}

#[cfg(windows)]
fn pcm_i16_block_samples(block: &[u8]) -> Vec<i16> {
    block
        .chunks_exact(2)
        .map(|sample| i16::from_le_bytes([sample[0], sample[1]]))
        .collect()
}

#[cfg(windows)]
#[test]
fn meeting_capture_reuses_converter_and_writer_storage_across_audio_and_silence() {
    let mut request = mono_capture_request("microphone", 480);
    request.sample_rate = 48_000;
    let source = WasapiMixFormat {
        channels: 1,
        block_align: 4,
        average_bytes_per_second: 192_000,
        ..stereo_float_mix_format(48_000)
    };
    let samples: [f32; MEETING_AEC_FRAME_SAMPLES] =
        std::array::from_fn(|i| (i as f32 - 240.0) / 220.0);
    let data: Vec<u8> = samples.into_iter().flat_map(f32::to_le_bytes).collect();
    let expected: Vec<u8> = samples
        .into_iter()
        .map(f32_to_i16)
        .flat_map(i16::to_le_bytes)
        .collect();
    let silence = [0; MEETING_SOURCE_BYTES];
    let mut converter = WasapiPcmConverter::new(source, &request);
    let mut payload = Vec::with_capacity(MEETING_SOURCE_BYTES);
    let address = payload.as_ptr();
    let mut buffers = None;
    let mut emitted = 0;
    for frame in 0..10_000 {
        let silent = frame % 7 == 1;
        let input = if silent { null() } else { data.as_ptr() };
        converter.convert_packet(input, 480, silent).unwrap();
        let current = (
            converter.mono_buffer.as_ptr(),
            converter.mono_buffer.capacity(),
            converter.pending_samples.as_ptr(),
            converter.pending_samples.capacity(),
        );
        assert_eq!(*buffers.get_or_insert(current), current);
        converter
            .drain_complete_blocks_into(&mut payload, |bytes| {
                assert_eq!(bytes.as_ptr(), address);
                assert_eq!(
                    bytes.as_slice(),
                    if silent {
                        silence.as_slice()
                    } else {
                        expected.as_slice()
                    }
                );
                emitted += 1;
                Ok(())
            })
            .unwrap();
        assert!(converter.pending_samples.is_empty());
        assert_eq!(converter.next_source_index, 0.0);
    }
    assert_eq!(emitted, 10_000);
    assert_eq!(
        converter
            .microphone_channel_selection
            .lock()
            .unwrap()
            .selected_channel,
        Some(0)
    );
    assert!(converter.drain_partial_block().is_none());
}

#[cfg(windows)]
#[test]
fn wasapi_capture_preserves_partial_packets_multiblock_order_and_owned_tail() {
    let mut request = mono_capture_request("loopback", 4);
    request.channels = 2;
    let mut converter = WasapiPcmConverter::new(stereo_float_mix_format(48_000), &request);
    let frames: [[f32; 2]; 28] = std::array::from_fn(|i| [i as f32 / 32.0; 2]);
    let expected: Vec<i16> = frames
        .iter()
        .step_by(3)
        .flat_map(|frame| [f32_to_i16(frame[0]); 2])
        .collect();
    let mut payload = Vec::new();
    let mut blocks = Vec::new();
    for packet in [&frames[..2], &frames[2..3], &frames[3..26], &frames[26..]] {
        let data = stereo_float_bytes(packet);
        converter
            .convert_packet(data.as_ptr(), packet.len() as u32, false)
            .unwrap();
        converter
            .drain_complete_blocks_into(&mut payload, |bytes| {
                // A capture-time preparation worker may take ownership of each block.
                blocks.push(std::mem::take(bytes));
                Ok(())
            })
            .unwrap();
    }
    assert_eq!(blocks.len(), 2);
    assert_eq!(pcm_i16_block_samples(&blocks[0]), expected[..8]);
    assert_eq!(pcm_i16_block_samples(&blocks[1]), expected[8..16]);
    let tail = converter.drain_partial_block().unwrap();
    assert_eq!(pcm_i16_block_samples(&tail), expected[16..]);
    assert!(converter.drain_partial_block().is_none());
}

#[cfg(windows)]
#[test]
fn wasapi_capture_stops_on_a_failed_block_without_replaying_the_batch() {
    let request = mono_capture_request("microphone", 4);
    let mut converter = WasapiPcmConverter::new(stereo_float_mix_format(16_000), &request);
    converter.convert_packet(null(), 13, true).unwrap();
    let mut sent = 0;
    let error = converter
        .drain_complete_blocks_into(&mut Vec::new(), |_| {
            sent += 1;
            if sent == 2 {
                Err("brokenPipe".into())
            } else {
                Ok(())
            }
        })
        .unwrap_err();
    assert_eq!(error, "brokenPipe");
    assert_eq!(sent, 2);
    assert_eq!(converter.pending_samples, [0]);
}

#[cfg(windows)]
#[test]
fn microphone_converter_preserves_antiphase_array_speech() {
    let request = mono_capture_request("microphone", 4);
    let frames = [[0.75, -0.75]; 4];
    let bytes = stereo_float_bytes(&frames);
    let mut converter = WasapiPcmConverter::new(stereo_float_mix_format(16_000), &request);

    let blocks = converter
        .push_packet(bytes.as_ptr(), frames.len() as u32, false)
        .unwrap();
    let samples = pcm_i16_block_samples(&blocks[0]);

    assert!(samples.iter().all(|sample| sample.unsigned_abs() > 20_000));
}

#[cfg(windows)]
#[test]
fn microphone_converter_selects_active_channel_beside_silent_channel() {
    let request = mono_capture_request("microphone", 4);
    let frames = [[0.0, 0.5]; 4];
    let bytes = stereo_float_bytes(&frames);
    let selection = Arc::new(Mutex::new(MicrophoneChannelSelectionState::default()));
    let mut converter = WasapiPcmConverter::with_channel_selection(
        stereo_float_mix_format(16_000),
        &request,
        Arc::clone(&selection),
    );

    let blocks = converter
        .push_packet(bytes.as_ptr(), frames.len() as u32, false)
        .unwrap();
    let samples = pcm_i16_block_samples(&blocks[0]);

    assert!(samples.iter().all(|sample| *sample > 15_000));
    assert_eq!(selection.lock().unwrap().selected_channel, Some(1));
}

#[cfg(windows)]
#[test]
fn loopback_converter_keeps_average_mix_for_antiphase_channels() {
    let request = mono_capture_request("loopback", 4);
    let frames = [[0.75, -0.75]; 4];
    let bytes = stereo_float_bytes(&frames);
    let mut converter = WasapiPcmConverter::new(stereo_float_mix_format(16_000), &request);

    let blocks = converter
        .push_packet(bytes.as_ptr(), frames.len() as u32, false)
        .unwrap();
    let samples = pcm_i16_block_samples(&blocks[0]);

    assert!(samples.iter().all(|sample| sample.unsigned_abs() <= 1));
}

#[cfg(windows)]
#[test]
fn microphone_channel_selection_survives_prewarm_handoff_with_hysteresis() {
    let request = mono_capture_request("microphone", 4);
    let selection = Arc::new(Mutex::new(MicrophoneChannelSelectionState::default()));
    let prewarm_frames = [[0.2, 0.6]; 4];
    let prewarm_bytes = stereo_float_bytes(&prewarm_frames);
    let mut prewarm_converter = WasapiPcmConverter::with_channel_selection(
        stereo_float_mix_format(16_000),
        &request,
        Arc::clone(&selection),
    );
    prewarm_converter
        .push_packet(prewarm_bytes.as_ptr(), prewarm_frames.len() as u32, false)
        .unwrap();
    assert_eq!(selection.lock().unwrap().selected_channel, Some(1));

    let live_frames = [[0.65, 0.6]; 4];
    let live_bytes = stereo_float_bytes(&live_frames);
    let mut live_converter = WasapiPcmConverter::with_channel_selection(
        stereo_float_mix_format(16_000),
        &request,
        Arc::clone(&selection),
    );
    let blocks = live_converter
        .push_packet(live_bytes.as_ptr(), live_frames.len() as u32, false)
        .unwrap();
    let samples = pcm_i16_block_samples(&blocks[0]);
    assert!(samples
        .iter()
        .all(|sample| (19_000..20_500).contains(sample)));
    assert_eq!(selection.lock().unwrap().selected_channel, Some(1));

    let stronger_frames = [[0.9, 0.4]; 4];
    let stronger_bytes = stereo_float_bytes(&stronger_frames);
    live_converter
        .push_packet(stronger_bytes.as_ptr(), stronger_frames.len() as u32, false)
        .unwrap();
    assert_eq!(selection.lock().unwrap().selected_channel, Some(0));
}

#[cfg(windows)]
#[test]
fn synthetic_capture_writes_prebuffer_then_live_frames() {
    use std::fs::OpenOptions;

    let _lock = audio_env_test_lock();
    let preparation_plan = EncoderPlan::parse(
        &json!({
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_virtual",
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 64,
            "maxPcmBytes": 1_048_576,
        }),
        16_000,
        1,
    )
    .unwrap();
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 32,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 2,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: Some(preparation_plan),
        artifact_target: None,
    };
    let (mut session, payload) = start_synthetic_capture_impl(request, None).unwrap();
    let pipe_path = payload["framePipe"].as_str().unwrap();
    assert_eq!(
        payload["acceptedAudioPreparation"]["implementation"],
        "wav_pcm16_virtual"
    );
    assert_eq!(payload["providerReplayFixtureExactEndAccepted"], false);

    let mut reader = OpenOptions::new().read(true).open(pipe_path).unwrap();
    let (first_header, first_payload) = read_test_audio_frame(&mut reader);
    let (second_header, second_payload) = read_test_audio_frame(&mut reader);
    let stop_thread = thread::spawn(move || session.stop("test"));
    let mut eos_count = 0_u32;
    let mut eos_timestamp_micros = None;
    for _ in 0..64 {
        let (header, payload) = read_test_audio_frame(&mut reader);
        if header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0 {
            eos_count += 1;
            assert_eq!(header.frame_count, 0);
            assert!(payload.is_empty());
            eos_timestamp_micros = Some(header.timestamp_micros);
            break;
        }
    }
    let stop_payload = stop_thread.join().unwrap();
    let mut trailing = [0_u8; 1];
    match reader.read(&mut trailing) {
        Ok(0) => {}
        Err(error)
            if matches!(
                error.raw_os_error(),
                Some(code)
                    if code == ERROR_NO_DATA as i32
                        || code
                            == windows_sys::Win32::Foundation::ERROR_PIPE_NOT_CONNECTED as i32
            ) => {}
        other => panic!("frame bytes appeared after EOS: {other:?}"),
    }

    assert_eq!(first_header.sequence, 0);
    assert_eq!(first_header.frame_count, 32);
    assert_eq!(first_header.channels, 1);
    assert_eq!(
        first_header.flags & AUDIO_FRAME_FLAG_PREBUFFER,
        AUDIO_FRAME_FLAG_PREBUFFER
    );
    assert_eq!(first_payload.len(), 64);
    assert_eq!(second_header.sequence, 1);
    assert_eq!(second_header.flags & AUDIO_FRAME_FLAG_PREBUFFER, 0);
    assert_eq!(second_payload.len(), 64);
    assert_eq!(stop_payload["stopped"], true);
    assert_eq!(stop_payload["eosWritten"], true);
    assert_eq!(eos_count, 1);
    assert!(eos_timestamp_micros.is_some_and(|value| value >= second_header.timestamp_micros));
    assert_eq!(stop_payload["audioPreparation"]["state"], "ready");
    assert_eq!(
        stop_payload["audioPreparation"]["virtualWavBytes"].as_u64(),
        stop_payload["audioPreparation"]["submittedPcmBytes"]
            .as_u64()
            .map(|bytes| bytes + 44)
    );
    let timing = &stop_payload["timingMarkers"];
    let last_frame = timing["last_audio_frame_captured"].as_i64().unwrap();
    let capture_stopped = timing["capture_stopped"].as_i64().unwrap();
    let tail_started = timing["encoder_tail_started"].as_i64().unwrap();
    let tail_completed = timing["encoder_tail_completed"].as_i64().unwrap();
    assert!(last_frame <= capture_stopped);
    assert!(capture_stopped <= tail_started);
    assert!(tail_started <= tail_completed);
    assert!(
        stop_payload["prebufferFramesWritten"]
            .as_u64()
            .unwrap_or_default()
            >= 1
    );
    assert!(
        stop_payload["liveFramesWritten"]
            .as_u64()
            .unwrap_or_default()
            >= 1
    );
}

#[cfg(windows)]
#[test]
fn provider_replay_fixture_exact_end_writes_padded_final_block_then_eos() {
    use std::fs::OpenOptions;

    let _lock = audio_env_test_lock();
    let fixture_path = env::temp_dir().join(format!(
        "scriber-provider-replay-exact-end-{}.s16le",
        Uuid::new_v4().simple()
    ));
    let fixture = (1_u8..=40).collect::<Vec<_>>();
    std::fs::write(&fixture_path, &fixture).unwrap();
    let fixture_path_text = fixture_path.to_string_lossy().to_string();
    let _fixture = set_audio_test_env(SYNTHETIC_MIC_PCM_ENV, &fixture_path_text);
    let _synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "1");
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let run_id = Uuid::new_v4().to_string();
    let _run_id = set_audio_test_env(PROVIDER_REPLAY_RUN_ID_ENV, &run_id);
    let request = CaptureRequest {
        sample_rate: 48_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: String::new(),
        native_endpoint_id_hash: String::new(),
        prebuffer_ms: 0,
        prewarm_id: String::new(),
        provider_replay_fixture_exact_end: true,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let mut state = AudioSidecarState::new();
    let payload = state.start_capture(request).unwrap();
    let stream_id = payload["streamId"].as_str().unwrap().to_string();
    let pipe_path = payload["framePipe"].as_str().unwrap();

    assert_eq!(payload["providerReplayFixtureExactEndAccepted"], true);
    assert_eq!(
        payload["requestedFormat"]["providerReplayFixtureExactEnd"],
        true
    );

    let mut reader = OpenOptions::new().read(true).open(pipe_path).unwrap();
    let (first_header, first_payload) = read_test_audio_frame(&mut reader);
    let (second_header, second_payload) = read_test_audio_frame(&mut reader);
    let (eos_header, eos_payload) = read_test_audio_frame(&mut reader);
    let mut session = state.capture_sessions.remove(&stream_id).unwrap();
    let stopped = session.stop("test");

    assert_eq!(first_header.sequence, 0);
    assert_eq!(first_header.flags, 0);
    assert_eq!(first_payload, fixture[..32]);
    assert_eq!(second_header.sequence, 1);
    assert_eq!(second_header.flags, 0);
    assert_eq!(second_payload[..8], fixture[32..]);
    assert_eq!(second_payload[8..], [0_u8; 24]);
    assert_eq!(eos_header.sequence, 2);
    assert_eq!(
        eos_header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM,
        AUDIO_FRAME_FLAG_END_OF_STREAM
    );
    assert_eq!(eos_header.frame_count, 0);
    assert!(eos_payload.is_empty());
    assert_eq!(stopped["liveFramesWritten"], 2);
    assert_eq!(stopped["framesWritten"], 2);
    assert_eq!(stopped["eosWritten"], true);
    assert!(stopped["writerError"].is_null());

    std::fs::remove_file(fixture_path).unwrap();
}

#[cfg(windows)]
#[test]
fn provider_replay_fixture_exact_end_marks_early_stop_as_interrupted_and_emits_eos() {
    use std::fs::OpenOptions;

    let _lock = audio_env_test_lock();
    let fixture_path = env::temp_dir().join(format!(
        "scriber-provider-replay-exact-end-interrupted-{}.s16le",
        Uuid::new_v4().simple()
    ));
    let block_size = 16_000_u32;
    let bytes_per_block = block_size as usize * 2;
    let fixture = vec![7_u8; bytes_per_block * 2];
    std::fs::write(&fixture_path, &fixture).unwrap();
    let fixture_path_text = fixture_path.to_string_lossy().to_string();
    let _fixture = set_audio_test_env(SYNTHETIC_MIC_PCM_ENV, &fixture_path_text);
    let _synthetic = set_audio_test_env(SYNTHETIC_CAPTURE_ENV, "1");
    let _disable_wasapi = set_audio_test_env(DISABLE_WASAPI_CAPTURE_ENV, "1");
    let run_id = Uuid::new_v4().to_string();
    let _run_id = set_audio_test_env(PROVIDER_REPLAY_RUN_ID_ENV, &run_id);
    let lease_id = Uuid::new_v4().simple().to_string();
    let artifact_path = env::temp_dir().join(format!("{lease_id}.wav"));
    let request = CaptureRequest::from_capture_payload(&json!({
        "sampleRate": 48_000,
        "channels": 1,
        "blockSize": block_size,
        "prebufferMs": 0,
        "prewarmId": "",
        "providerReplayFixtureExactEnd": true,
        "captureKind": "microphone",
        "audioPreparation": {
            "schemaVersion": "1",
            "format": "wav_pcm16",
            "implementation": "wav_pcm16_file_v1",
            "sampleRate": 48_000,
            "channels": 1,
            "bitsPerSample": 16,
            "queueCapacityFrames": 8,
            "maxPcmBytes": bytes_per_block * 2,
        },
        "artifactLease": {
            "schemaVersion": "1",
            "leaseId": lease_id,
            "path": artifact_path,
        },
    }))
    .unwrap();
    let mut state = AudioSidecarState::new();
    let payload = state.start_capture(request).unwrap();
    let stream_id = payload["streamId"].as_str().unwrap().to_string();
    let pipe_path = payload["framePipe"].as_str().unwrap();
    let mut reader = OpenOptions::new().read(true).open(pipe_path).unwrap();

    let (first_header, first_payload) = read_test_audio_frame(&mut reader);
    let mut session = state.capture_sessions.remove(&stream_id).unwrap();
    let stop_thread = thread::spawn(move || session.stop("testEarlyStop"));
    let (eos_header, eos_payload) = read_test_audio_frame(&mut reader);
    let stopped = stop_thread.join().unwrap();

    assert_eq!(first_header.sequence, 0);
    assert_eq!(first_header.frame_count, block_size);
    assert_eq!(first_payload, fixture[..bytes_per_block]);
    assert_eq!(eos_header.sequence, 1);
    assert_eq!(
        eos_header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM,
        AUDIO_FRAME_FLAG_END_OF_STREAM
    );
    assert_eq!(eos_header.frame_count, 0);
    assert!(eos_payload.is_empty());
    assert_eq!(stopped["framesWritten"], 1);
    assert_eq!(stopped["liveFramesWritten"], 1);
    assert_eq!(stopped["eosWritten"], true);
    assert_eq!(
        stopped["writerError"],
        PROVIDER_REPLAY_FIXTURE_EXACT_END_INTERRUPTED
    );
    assert_eq!(stopped["audioPreparation"]["state"], "invalidated");
    assert_eq!(stopped["audioPreparation"]["reason"], "captureFailed");
    assert_eq!(stopped["audioPreparation"]["artifactExposed"], false);
    assert!(!artifact_path.exists());

    std::fs::remove_file(fixture_path).unwrap();
}

#[cfg(windows)]
#[test]
fn synthetic_capture_adopts_prewarm_buffer_before_live_frames() {
    use std::fs::OpenOptions;

    let _lock = audio_env_test_lock();
    let prewarm_request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 1,
        prewarm_id: "".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let (mut prewarm_session, _) = start_synthetic_prewarm_impl(prewarm_request).unwrap();
    let adopted = prewarm_session.begin_handoff().unwrap();
    assert_eq!(adopted.block_count, 1);
    let prewarm_stop = prewarm_session.stop("adoptedIntoCapture");

    let capture_request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 1,
        prewarm_id: adopted.prewarm_id.clone(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let (mut capture_session, payload) =
        start_synthetic_capture_impl(capture_request, Some((adopted, prewarm_stop))).unwrap();
    let pipe_path = payload["framePipe"].as_str().unwrap();

    let mut reader = OpenOptions::new().read(true).open(pipe_path).unwrap();
    let (first_header, first_payload) = read_test_audio_frame(&mut reader);
    let (second_header, second_payload) = read_test_audio_frame(&mut reader);
    let stop_thread = thread::spawn(move || capture_session.stop("test"));
    let mut eos_seen = false;
    for _ in 0..64 {
        let (header, payload) = read_test_audio_frame(&mut reader);
        if header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0 {
            assert_eq!(header.frame_count, 0);
            assert!(payload.is_empty());
            eos_seen = true;
            break;
        }
    }
    let stop_payload = stop_thread.join().unwrap();

    assert_eq!(payload["adoptedPrewarm"]["adopted"], true);
    assert_eq!(payload["adoptedPrewarm"]["blocks"], 1);
    assert_eq!(
        payload["adoptedPrewarm"]["stop"]["reason"],
        "adoptedIntoCapture"
    );
    assert_eq!(first_header.sequence, 0);
    assert_eq!(
        first_header.flags & AUDIO_FRAME_FLAG_PREBUFFER,
        AUDIO_FRAME_FLAG_PREBUFFER
    );
    assert_eq!(first_payload.len(), 32);
    assert_eq!(second_header.sequence, 1);
    assert_eq!(second_header.flags & AUDIO_FRAME_FLAG_PREBUFFER, 0);
    assert_eq!(second_payload.len(), 32);
    assert!(eos_seen);
    assert_eq!(stop_payload["eosWritten"], true);
    assert_eq!(stop_payload["prebufferFramesWritten"], 1);
    assert!(
        stop_payload["liveFramesWritten"]
            .as_u64()
            .unwrap_or_default()
            >= 1
    );
}

#[cfg(windows)]
#[test]
fn wasapi_capture_payload_can_defer_ready_for_adopted_prewarm() {
    let request = CaptureRequest {
        sample_rate: 16_000,
        channels: 1,
        block_size: 16,
        device_preference: "default".to_string(),
        port_audio_label: "".to_string(),
        native_endpoint_id_hash: "".to_string(),
        prebuffer_ms: 400,
        prewarm_id: "prewarm-1".to_string(),
        provider_replay_fixture_exact_end: false,
        capture_kind: "microphone".to_string(),
        clock_origin: None,
        audio_preparation: None,
        artifact_target: None,
    };
    let adopted = AdoptedPrewarm {
        prewarm_id: "prewarm-1".to_string(),
        source: "wasapi-prewarm",
        block_count: 1,
        audio_frame_count: 16,
        payload_bytes: 32,
        blocks: vec![vec![0; 32]],
        native_endpoint_id_hash: Value::String("prewarm-endpoint-hash".to_string()),
        endpoint_selection: json!({
            "mode": "default",
            "selectedNativeEndpointIdHash": "prewarm-endpoint-hash",
            "usedDefaultEndpoint": true,
        }),
        mix_format_payload: json!({
            "sampleRate": 48_000,
            "channels": 2,
        }),
        resampler_payload: json!({
            "sourceSampleRate": 48_000,
            "targetSampleRate": 16_000,
            "sourceChannels": 2,
            "targetChannels": 1,
            "method": "nearest",
        }),
        microphone_channel_selection: Arc::new(Mutex::new(
            MicrophoneChannelSelectionState::default(),
        )),
    };
    let stop_payload = json!({
        "stopped": false,
        "reason": "pendingCaptureReady",
    });

    let payload = wasapi_capture_payload(
        "stream-1",
        r"\\.\pipe\scriber-audio-test",
        &request,
        Some(&(adopted, stop_payload)),
        None,
        true,
    );

    assert_eq!(payload["captureAvailable"], true);
    assert_eq!(payload["wasapiCapture"], true);
    assert_eq!(payload["providerReplayFixtureExactEndAccepted"], false);
    assert_eq!(payload["wasapiReadyDeferred"], true);
    assert_eq!(payload["firstFramesFromAdoptedPrewarm"], true);
    assert_eq!(payload["wasapiClientReused"], false);
    assert_eq!(
        payload["handoffMode"],
        "overlap-capture-start-before-prewarm-stop"
    );
    assert_eq!(payload["nativeEndpointIdHash"], "prewarm-endpoint-hash");
    assert_eq!(payload["adoptedPrewarm"]["adopted"], true);
    assert_eq!(payload["adoptedPrewarm"]["blocks"], 1);
    assert_eq!(payload["endpointSelection"]["mode"], "default");
    assert_eq!(payload["mixFormat"]["sampleRate"], 48_000);
    assert_eq!(payload["resampler"]["sourceSampleRate"], 48_000);
}

#[test]
fn adopted_prewarm_stop_payload_is_patched_after_overlap_start() {
    let mut payload = serde_json::json!({
        "adoptedPrewarm": {
            "adopted": true,
            "blocks": 12,
            "stop": {
                "stopped": false,
                "reason": "pendingCaptureReady"
            }
        }
    });

    patch_adopted_prewarm_stop_payload(
        &mut payload,
        serde_json::json!({
            "stopped": true,
            "reason": "adoptedIntoCapture",
            "totalBlocksObserved": 155
        }),
        "overlap-capture-start-before-prewarm-stop",
    );

    assert_eq!(payload["adoptedPrewarm"]["adopted"], true);
    assert_eq!(payload["adoptedPrewarm"]["blocks"], 12);
    assert_eq!(payload["adoptedPrewarm"]["stop"]["stopped"], true);
    assert_eq!(
        payload["adoptedPrewarm"]["stop"]["reason"],
        "adoptedIntoCapture"
    );
    assert_eq!(
        payload["adoptedPrewarm"]["stop"]["totalBlocksObserved"],
        155
    );
    assert_eq!(
        payload["adoptedPrewarm"]["handoffMode"],
        "overlap-capture-start-before-prewarm-stop"
    );
}

#[cfg(windows)]
fn read_test_audio_frame<R: std::io::Read>(reader: &mut R) -> (AudioFrameHeader, Vec<u8>) {
    let mut header_bytes = [0_u8; AUDIO_FRAME_HEADER_LEN];
    reader.read_exact(&mut header_bytes).unwrap();
    let header = AudioFrameHeader::decode(&header_bytes).unwrap();
    let mut frame_payload = vec![0_u8; header.payload_len as usize];
    reader.read_exact(&mut frame_payload).unwrap();
    (header, frame_payload)
}

#[test]
fn prewarm_idle_poll_drains_before_the_wasapi_buffer_overflows() {
    // 450 ms as requested, and 22 ms as Windows grants without a duration.
    assert_eq!(prewarm_idle_poll_ms(21_600, 48_000), 150);
    assert_eq!(prewarm_idle_poll_ms(1_056, 48_000), 7);
    assert_eq!(prewarm_idle_poll_ms(0, 48_000), 5);
    for frames in [480, 1_056, 4_800, 21_600, 96_000] {
        let buffer_ms = frames * 1_000 / 48_000;
        assert!(prewarm_idle_poll_ms(frames, 48_000) <= buffer_ms / 2);
    }
}

#[test]
fn idle_progress_counts_batches_shorter_than_one_block() {
    let mut progress = IdleBlockProgress::default();
    // 1056 frames at 48 kHz are 352 frames at 16 kHz, less than one block.
    let blocks: u64 = (0..100)
        .map(|_| progress.advance(1_056, 16_000, 48_000, 512))
        .sum();
    assert_eq!(blocks, 100 * 352 / 512);
}
