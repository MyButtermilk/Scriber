impl CaptureWriterStats {
    fn start_audio_preparation(&mut self, request: &CaptureRequest) {
        let Some(plan) = request.audio_preparation.clone() else {
            return;
        };
        let worker = match request.artifact_target.clone() {
            Some(target) => AudioPreparationWorker::start_file(plan.clone(), target),
            None => AudioPreparationWorker::start(plan.clone()),
        };
        match worker {
            Ok(worker) => self.audio_preparation_worker = Some(worker),
            Err(error) => {
                // This path is an optional local candidate. Failure to create
                // it must never abort or stall authoritative PCM capture.
                self.audio_preparation_result = Some(json!({
                    "state": "failed",
                    "reason": error.code(),
                    "plan": plan.to_payload(),
                    "artifactExposed": false,
                }));
            }
        }
    }

    fn submit_audio_preparation(&mut self, payload: SharedPcmSegment) {
        let Some(worker) = self.audio_preparation_worker.as_mut() else {
            return;
        };
        if worker.try_submit(payload) == AudioPreparationSubmit::CandidateInvalidated
            && self.audio_preparation_result.is_none()
        {
            self.audio_preparation_result = Some(json!({
                "state": "invalidated",
                "reason": "encoderQueueFullOrDisconnected",
                "plan": worker.plan().to_payload(),
                "artifactExposed": false,
            }));
        }
    }

    fn finish_audio_preparation(&mut self, capture_succeeded: bool) {
        let Some(mut worker) = self.audio_preparation_worker.take() else {
            return;
        };
        if !capture_succeeded {
            worker.invalidate("captureFailed");
        }
        self.encoder_tail_started_timestamp_ns = query_performance_timestamp_ns();
        self.audio_preparation_result = Some(match worker.finish() {
            Ok(result) => result.summary_payload(),
            Err(error) => json!({
                "state": "failed",
                "reason": error.code(),
                "artifactExposed": false,
            }),
        });
        self.encoder_tail_completed_timestamp_ns = query_performance_timestamp_ns();
    }

    fn timing_markers_payload(&self) -> Value {
        json!({
            "last_audio_frame_captured": self.last_audio_frame_captured_timestamp_ns,
            "capture_stopped": self.capture_stopped_timestamp_ns,
            "encoder_tail_started": self.encoder_tail_started_timestamp_ns,
            "encoder_tail_completed": self.encoder_tail_completed_timestamp_ns,
        })
    }
}

struct CaptureSession {
    stream_id: String,
    source: &'static str,
    worker: CaptureSessionWorker,
    started_at: Instant,
}

enum CaptureSessionWorker {
    Dedicated {
        stop_tx: Sender<()>,
        join_handle: Option<JoinHandle<CaptureWriterStats>>,
    },
    PromotedPrewarm(Box<PrewarmSession>),
}

impl CaptureSession {
    fn worker_finished(&self) -> bool {
        match &self.worker {
            CaptureSessionWorker::Dedicated { join_handle, .. } => join_handle
                .as_ref()
                .map(|handle| handle.is_finished())
                .unwrap_or(true),
            CaptureSessionWorker::PromotedPrewarm(session) => session.worker_finished(),
        }
    }

    fn status(&self) -> Value {
        let worker_finished = self.worker_finished();
        json!({
            "sidecar": SIDECAR_NAME,
            "active": !worker_finished,
            "streamId": self.stream_id,
            "reason": if worker_finished { "captureWorkerFinished" } else { "active" },
            "source": self.source,
            "workerFinished": worker_finished,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }

    fn try_demote_to_prewarm(
        self,
        reason: &str,
    ) -> Result<(PrewarmSession, Value), CaptureSession> {
        let CaptureSession {
            stream_id,
            source,
            worker,
            started_at,
        } = self;
        match worker {
            CaptureSessionWorker::PromotedPrewarm(mut session) if !session.worker_finished() => {
                match session.demote_promoted_capture(&stream_id, reason, started_at) {
                    Ok(payload) => Ok((*session, payload)),
                    Err(_) => Err(CaptureSession {
                        stream_id,
                        source,
                        worker: CaptureSessionWorker::PromotedPrewarm(session),
                        started_at,
                    }),
                }
            }
            other => Err(CaptureSession {
                stream_id,
                source,
                worker: other,
                started_at,
            }),
        }
    }

    fn stop(&mut self, reason: &str) -> Value {
        if let CaptureSessionWorker::PromotedPrewarm(session) = &mut self.worker {
            return session.stop_promoted_capture(&self.stream_id, reason, self.started_at);
        }

        let CaptureSessionWorker::Dedicated {
            stop_tx,
            join_handle,
        } = &mut self.worker
        else {
            unreachable!("promoted capture returned above")
        };
        let _ = stop_tx.send(());
        let stats = join_handle
            .take()
            .map(|handle| {
                handle.join().unwrap_or_else(|_| CaptureWriterStats {
                    error: Some("writerThreadPanicked".to_string()),
                    ..CaptureWriterStats::default()
                })
            })
            .unwrap_or_default();

        json!({
            "sidecar": SIDECAR_NAME,
            "stopped": true,
            "streamId": self.stream_id,
            "reason": reason,
            "source": self.source,
            "connected": stats.connected,
            "framesWritten": stats.frames_written,
            "prebufferFramesWritten": stats.prebuffer_frames_written,
            "liveFramesWritten": stats.live_frames_written,
            "bytesWritten": stats.bytes_written,
            "eosWritten": stats.eos_written,
            "audioPreparation": stats.audio_preparation_result,
            "timingMarkers": stats.timing_markers_payload(),
            "deferredPrewarmStop": stats.deferred_prewarm_stop,
            "writerError": stats.error,
            "wasapiClientReused": false,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }
}

#[derive(Debug, Default)]
struct MeetingRelayStats {
    frames_processed: u64,
    bytes_forwarded: u64,
    aec_render_active_frames: u64,
    aec_render_energy: f64,
    aec_raw_mic_energy: f64,
    aec_clean_mic_energy: f64,
    microphone_padding_frames: u64,
    system_padding_frames: u64,
    max_input_skew_micros: u64,
    error: Option<String>,
}

impl MeetingRelayStats {
    fn aec_metrics(&self, enabled: bool) -> Value {
        let echo_reduction_db = if enabled
            && self.aec_render_active_frames > 0
            && self.aec_raw_mic_energy > 0.0
            && self.aec_clean_mic_energy > 0.0
        {
            Some(
                (10.0 * (self.aec_raw_mic_energy / self.aec_clean_mic_energy).log10())
                    .clamp(-60.0, 60.0),
            )
        } else {
            None
        };
        json!({
            "measurement": "render-active-raw-to-clean-energy-ratio",
            "renderActiveFrames": self.aec_render_active_frames,
            "renderActiveDurationMs": self.aec_render_active_frames.saturating_mul(10),
            "renderEnergy": self.aec_render_energy,
            "rawMicEnergy": self.aec_raw_mic_energy,
            "cleanMicEnergy": self.aec_clean_mic_energy,
            "echoReductionDb": echo_reduction_db,
        })
    }
}

struct MeetingCaptureSession {
    meeting_capture_id: String,
    capture_stream_ids: Vec<String>,
    stop_tx: Sender<()>,
    join_handle: Option<JoinHandle<MeetingRelayStats>>,
    started_at: Instant,
    aec_enabled: bool,
}

impl MeetingCaptureSession {
    fn worker_finished(&self) -> bool {
        self.join_handle
            .as_ref()
            .map(|handle| handle.is_finished())
            .unwrap_or(true)
    }

    fn status(&self) -> Value {
        let finished = self.worker_finished();
        json!({
            "active": !finished,
            "meetingCaptureId": self.meeting_capture_id,
            "reason": if finished { "meetingRelayFinished" } else { "active" },
            "workerFinished": finished,
            "aecActive": self.aec_enabled && !finished,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }

    fn stop(&mut self, reason: &str) -> Value {
        let _ = self.stop_tx.send(());
        let stats = self
            .join_handle
            .take()
            .map(|handle| {
                handle.join().unwrap_or_else(|_| MeetingRelayStats {
                    error: Some("meetingRelayThreadPanicked".to_string()),
                    ..Default::default()
                })
            })
            .unwrap_or_default();
        let aec_metrics = stats.aec_metrics(self.aec_enabled);
        json!({
            "stopped": true, "meetingCaptureId": self.meeting_capture_id, "reason": reason,
            "aecActive": false, "framesProcessed": stats.frames_processed,
            "bytesForwarded": stats.bytes_forwarded, "relayError": stats.error,
            "microphonePaddingFrames": stats.microphone_padding_frames,
            "systemPaddingFrames": stats.system_padding_frames,
            "maxInputSkewMicros": stats.max_input_skew_micros,
            "aecMetrics": aec_metrics,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }
}

#[cfg(windows)]
fn start_meeting_aec_relay(
    meeting_capture_id: &str,
    microphone_stream_id: String,
    system_stream_id: String,
    microphone_pipe: String,
    system_pipe: String,
    delay_ms: i32,
    aec_enabled: bool,
) -> Result<(MeetingCaptureSession, Value), String> {
    let pipe_specs = [
        (
            "mic_raw",
            format!(r"\\.\pipe\scriber-meeting-{meeting_capture_id}-mic-raw"),
        ),
        (
            "system",
            format!(r"\\.\pipe\scriber-meeting-{meeting_capture_id}-system"),
        ),
        (
            "mic_clean",
            format!(r"\\.\pipe\scriber-meeting-{meeting_capture_id}-mic-clean"),
        ),
    ];
    let mut handles = Vec::new();
    for (_, path) in &pipe_specs {
        match create_meeting_output_pipe(path) {
            Ok(handle) => handles.push(handle),
            Err(error) => {
                for handle in handles {
                    unsafe {
                        CloseHandle(handle);
                    }
                }
                return Err(error);
            }
        }
    }
    let (stop_tx, stop_rx) = mpsc::channel();
    let thread_handles: Vec<isize> = handles.iter().map(|handle| *handle as isize).collect();
    #[cfg(test)]
    let test_burst = tests::meeting_pipe_fixture();
    let join_handle = thread::Builder::new()
        .name("scriber-meeting-localvqe-relay".to_string())
        .spawn(move || {
            run_meeting_aec_relay(
                microphone_pipe,
                system_pipe,
                thread_handles,
                stop_rx,
                delay_ms,
                aec_enabled,
                #[cfg(test)]
                test_burst,
            )
        })
        .map_err(|error| {
            for handle in handles {
                unsafe {
                    CloseHandle(handle);
                }
            }
            format!("meeting LocalVQE relay thread spawn failed: {error}")
        })?;
    let session = MeetingCaptureSession {
        meeting_capture_id: meeting_capture_id.to_string(),
        capture_stream_ids: vec![microphone_stream_id, system_stream_id],
        stop_tx,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        aec_enabled,
    };
    let sources = json!([
        {"source": "microphone", "trackKind": "mic_raw", "framePipe": pipe_specs[0].1,
         "timelineOffsetMs": 0},
        {"source": "system", "trackKind": "system", "framePipe": pipe_specs[1].1,
         "timelineOffsetMs": 0},
        {"source": "mic_clean", "trackKind": "mic_clean", "framePipe": pipe_specs[2].1,
         "timelineOffsetMs": 0},
    ]);
    Ok((session, sources))
}

#[cfg(not(windows))]
fn start_meeting_aec_relay(
    _meeting_capture_id: &str,
    _microphone_stream_id: String,
    _system_stream_id: String,
    _microphone_pipe: String,
    _system_pipe: String,
    _delay_ms: i32,
    _aec_enabled: bool,
) -> Result<(MeetingCaptureSession, Value), String> {
    Err("meeting LocalVQE relay is only implemented on Windows".to_string())
}

#[derive(Debug, Default)]
struct PrewarmStats {
    total_blocks_observed: u64,
    total_audio_frames_observed: u64,
    buffered_blocks: u64,
    buffered_audio_frames: u64,
    buffered_payload_bytes: u64,
    promoted_capture: Option<CaptureWriterStats>,
    error: Option<String>,
}

struct PrewarmPromotionRequest {
    pipe: PromotionPipeHandle,
    request: CaptureRequest,
    current_endpoint_id_hash: Value,
    decision: Arc<PrewarmPromotionDecision>,
    accepted_tx: Sender<Result<PrewarmPromotionAccepted, PrewarmPromotionFailure>>,
}

enum PrewarmWorkerCommand {
    Stop,
    Promote(Box<PrewarmPromotionRequest>),
    DemoteToPrewarm(Sender<CaptureWriterStats>),
}

#[derive(Debug)]
struct Win32WakeEvent {
    #[cfg(windows)]
    raw: isize,
}

impl Win32WakeEvent {
    fn new() -> Option<Self> {
        #[cfg(windows)]
        {
            let handle = unsafe { CreateEventW(null(), 0, 0, null()) };
            if handle.is_null() {
                None
            } else {
                Some(Self {
                    raw: handle as isize,
                })
            }
        }
        #[cfg(not(windows))]
        {
            None
        }
    }

    fn signal(&self) {
        #[cfg(windows)]
        if self.raw != 0 {
            unsafe {
                SetEvent(self.raw as HANDLE);
            }
        }
    }

    #[cfg(windows)]
    fn raw(&self) -> HANDLE {
        self.raw as HANDLE
    }
}

impl Drop for Win32WakeEvent {
    fn drop(&mut self) {
        #[cfg(windows)]
        if self.raw != 0 {
            unsafe {
                CloseHandle(self.raw as HANDLE);
            }
            self.raw = 0;
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct PrewarmPromotionAccepted {
    blocks: u64,
    audio_frames: u64,
    payload_bytes: u64,
}

const PREWARM_PROMOTION_PENDING: u8 = 0;
const PREWARM_PROMOTION_ACCEPTED: u8 = 1;
const PREWARM_PROMOTION_CANCELLED: u8 = 2;

#[derive(Debug, Default)]
struct PrewarmPromotionDecision {
    state: AtomicU8,
}

impl PrewarmPromotionDecision {
    fn try_accept(&self) -> bool {
        self.state
            .compare_exchange(
                PREWARM_PROMOTION_PENDING,
                PREWARM_PROMOTION_ACCEPTED,
                Ordering::AcqRel,
                Ordering::Acquire,
            )
            .is_ok()
    }

    fn cancel_if_pending(&self) -> bool {
        self.state
            .compare_exchange(
                PREWARM_PROMOTION_PENDING,
                PREWARM_PROMOTION_CANCELLED,
                Ordering::AcqRel,
                Ordering::Acquire,
            )
            .is_ok()
    }
}

struct PromotionEndpointResolverLease;

impl PromotionEndpointResolverLease {
    fn try_acquire() -> Option<Self> {
        PROMOTION_ENDPOINT_RESOLVER_ACTIVE
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .ok()
            .map(|_| Self)
    }
}

impl Drop for PromotionEndpointResolverLease {
    fn drop(&mut self) {
        PROMOTION_ENDPOINT_RESOLVER_ACTIVE.store(false, Ordering::Release);
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PrewarmPromotionFallback {
    AdoptWithOverlap,
    ColdWithOverlap,
    Abort,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct PrewarmPromotionFailure {
    reason: String,
    fallback: PrewarmPromotionFallback,
}

impl PrewarmPromotionFailure {
    fn new(reason: impl Into<String>, fallback: PrewarmPromotionFallback) -> Self {
        Self {
            reason: reason.into(),
            fallback,
        }
    }
}

#[derive(Debug)]
struct PromotionPipeHandle {
    raw: isize,
}

impl PromotionPipeHandle {
    fn new(raw: isize) -> Self {
        Self { raw }
    }

    #[cfg(windows)]
    fn raw(&self) -> HANDLE {
        self.raw as HANDLE
    }
}

impl Drop for PromotionPipeHandle {
    fn drop(&mut self) {
        #[cfg(windows)]
        if self.raw != 0 && self.raw != INVALID_HANDLE_VALUE as isize {
            unsafe {
                CloseHandle(self.raw as HANDLE);
            }
            self.raw = 0;
        }
    }
}

#[derive(Debug, Default)]
struct PrewarmHandoffTail {
    blocks: VecDeque<Vec<u8>>,
    payload_bytes: usize,
    max_payload_bytes: usize,
    overflowed: bool,
}

#[derive(Debug, Default)]
struct PrewarmBuffer {
    max_blocks: usize,
    blocks: VecDeque<Vec<u8>>,
    handoff_tail: Option<PrewarmHandoffTail>,
    total_blocks_observed: u64,
    last_audio_frame_at: Option<Instant>,
    idle_buffered_blocks: u64,
    idle_buffered_payload_bytes: u64,
}

impl PrewarmBuffer {
    fn new(max_blocks: u32) -> Self {
        Self {
            max_blocks: max_blocks as usize,
            blocks: VecDeque::new(),
            handoff_tail: None,
            total_blocks_observed: 0,
            last_audio_frame_at: None,
            idle_buffered_blocks: 0,
            idle_buffered_payload_bytes: 0,
        }
    }

    fn has_active_handoff(&self) -> bool {
        self.handoff_tail.is_some()
    }

    fn note_idle_progress(
        &mut self,
        observed_blocks_delta: u64,
        buffered_blocks: u64,
        buffered_payload_bytes: u64,
    ) {
        self.total_blocks_observed = self
            .total_blocks_observed
            .saturating_add(observed_blocks_delta);
        self.last_audio_frame_at = Some(Instant::now());
        if self.blocks.is_empty() && self.handoff_tail.is_none() {
            let capped = buffered_blocks.min(self.max_blocks as u64);
            self.idle_buffered_blocks = capped;
            self.idle_buffered_payload_bytes = if capped == 0 {
                0
            } else {
                buffered_payload_bytes
            };
        }
    }

    fn push(&mut self, payload: Vec<u8>) -> Result<(), &'static str> {
        // Track physical frame progress independently of retained prebuffer
        // contents, including when prebuffering is disabled.
        self.idle_buffered_blocks = 0;
        self.idle_buffered_payload_bytes = 0;
        self.total_blocks_observed = self.total_blocks_observed.saturating_add(1);
        self.last_audio_frame_at = Some(Instant::now());
        if let Some(handoff_tail) = self.handoff_tail.as_mut() {
            let next_payload_bytes = handoff_tail.payload_bytes.saturating_add(payload.len());
            if next_payload_bytes > handoff_tail.max_payload_bytes {
                handoff_tail.overflowed = true;
                return Err("prewarmHandoffTailOverflow");
            }
            handoff_tail.blocks.push_back(payload);
            handoff_tail.payload_bytes = next_payload_bytes;
            return Ok(());
        }
        if self.max_blocks == 0 {
            return Ok(());
        }
        while self.blocks.len() >= self.max_blocks {
            self.blocks.pop_front();
        }
        self.blocks.push_back(payload);
        Ok(())
    }

    fn begin_handoff(&mut self) -> Result<Vec<Vec<u8>>, &'static str> {
        self.begin_handoff_with_limit(None)
    }

    fn begin_handoff_with_limit(
        &mut self,
        tail_limit_override: Option<usize>,
    ) -> Result<Vec<Vec<u8>>, &'static str> {
        if self.handoff_tail.is_some() {
            return Err("prewarmHandoffAlreadyStarted");
        }
        let rolling_payload_bytes = self.rolling_payload_bytes();
        let max_payload_bytes = tail_limit_override.unwrap_or_else(|| {
            rolling_payload_bytes.saturating_mul(4).clamp(
                PREWARM_HANDOFF_TAIL_MIN_BYTES,
                PREWARM_HANDOFF_TAIL_MAX_BYTES,
            )
        });
        self.handoff_tail = Some(PrewarmHandoffTail {
            max_payload_bytes,
            ..PrewarmHandoffTail::default()
        });
        // Transfer rather than clone the initial rolling window. From this
        // exact lock boundary onward every producer block goes to handoff_tail,
        // so the two collections are disjoint and preserve arrival order.
        Ok(self.blocks.drain(..).collect())
    }

    fn finish_handoff(&mut self) -> Result<Vec<Vec<u8>>, &'static str> {
        let handoff_tail = self.handoff_tail.take().ok_or("prewarmHandoffNotStarted")?;
        if handoff_tail.overflowed {
            return Err("prewarmHandoffTailOverflow");
        }
        Ok(handoff_tail.blocks.into_iter().collect())
    }

    fn abort_handoff(&mut self) -> (u64, u64) {
        self.handoff_tail
            .take()
            .map(|tail| {
                (
                    tail.blocks.len() as u64,
                    tail.payload_bytes.min(u64::MAX as usize) as u64,
                )
            })
            .unwrap_or((0, 0))
    }

    fn restore_handoff_snapshot(&mut self, snapshot: Vec<Vec<u8>>) {
        let mut restored = VecDeque::from(snapshot);
        if let Some(tail) = self.handoff_tail.take() {
            restored.extend(tail.blocks);
        }
        restored.extend(self.blocks.drain(..));
        if self.max_blocks == 0 {
            restored.clear();
        } else {
            while restored.len() > self.max_blocks {
                restored.pop_front();
            }
        }
        self.blocks = restored;
    }

    fn block_count(&self) -> u64 {
        let live = (self.blocks.len() as u64).saturating_add(
            self.handoff_tail
                .as_ref()
                .map(|tail| tail.blocks.len() as u64)
                .unwrap_or(0),
        );
        if live > 0 {
            live
        } else {
            self.idle_buffered_blocks
        }
    }

    fn audio_frame_count(&self, block_size: u32) -> u64 {
        self.block_count().saturating_mul(u64::from(block_size))
    }

    fn payload_bytes(&self) -> u64 {
        let live = (self
            .blocks
            .iter()
            .map(|block| block.len() as u64)
            .sum::<u64>())
        .saturating_add(
            self.handoff_tail
                .as_ref()
                .map(|tail| tail.payload_bytes.min(u64::MAX as usize) as u64)
                .unwrap_or(0),
        );
        if live > 0 {
            live
        } else {
            self.idle_buffered_payload_bytes
        }
    }

    fn rolling_payload_bytes(&self) -> usize {
        self.blocks
            .iter()
            .fold(0_usize, |total, block| total.saturating_add(block.len()))
    }
}

#[cfg(test)]
fn patch_adopted_prewarm_stop_payload(
    payload: &mut Value,
    stop_payload: Value,
    handoff_mode: &str,
) {
    if let Value::Object(root) = payload {
        if let Some(Value::Object(adopted)) = root.get_mut("adoptedPrewarm") {
            adopted.insert("stop".to_string(), stop_payload);
            adopted.insert(
                "handoffMode".to_string(),
                Value::String(handoff_mode.to_string()),
            );
        }
    }
}

struct PrewarmSession {
    prewarm_id: String,
    source: &'static str,
    request: CaptureRequest,
    control_tx: Sender<PrewarmWorkerCommand>,
    wake_event: Option<Arc<Win32WakeEvent>>,
    join_handle: Option<JoinHandle<PrewarmStats>>,
    started_at: Instant,
    buffer: Arc<Mutex<PrewarmBuffer>>,
    block_size: u32,
    native_endpoint_id_hash: Value,
    endpoint_selection: Value,
    mix_format_payload: Value,
    resampler_payload: Value,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
}

type FinishedPrewarmHandoff = (Value, Result<Vec<Vec<u8>>, String>);

struct BoundedPrewarmJoin {
    stats: PrewarmStats,
    timed_out: bool,
}

impl PrewarmSession {
    fn begin_handoff(&self) -> Result<AdoptedPrewarm, String> {
        let (blocks, payload_bytes) = self
            .buffer
            .lock()
            .map_err(|_| "prewarmBufferLockPoisoned".to_string())
            .and_then(|mut buffer| {
                let blocks = buffer.begin_handoff().map_err(str::to_string)?;
                let payload_bytes = blocks.iter().map(|block| block.len() as u64).sum::<u64>();
                Ok((blocks, payload_bytes))
            })?;
        Ok(AdoptedPrewarm {
            prewarm_id: self.prewarm_id.clone(),
            source: self.source,
            block_count: blocks.len() as u64,
            audio_frame_count: (blocks.len() as u64).saturating_mul(u64::from(self.block_size)),
            payload_bytes,
            blocks,
            native_endpoint_id_hash: self.native_endpoint_id_hash.clone(),
            endpoint_selection: self.endpoint_selection.clone(),
            mix_format_payload: self.mix_format_payload.clone(),
            resampler_payload: self.resampler_payload.clone(),
            microphone_channel_selection: Arc::clone(&self.microphone_channel_selection),
        })
    }

    fn signal_worker(&self) {
        if let Some(wake) = self.wake_event.as_ref() {
            wake.signal();
        }
    }

    fn join_worker(&mut self) -> PrewarmStats {
        let _ = self.control_tx.send(PrewarmWorkerCommand::Stop);
        self.signal_worker();
        self.join_handle
            .take()
            .map(|handle| {
                handle.join().unwrap_or_else(|_| PrewarmStats {
                    error: Some("prewarmThreadPanicked".to_string()),
                    ..PrewarmStats::default()
                })
            })
            .unwrap_or_default()
    }

    fn request_stop(&self) {
        let _ = self.control_tx.send(PrewarmWorkerCommand::Stop);
        self.signal_worker();
    }

    fn join_worker_bounded(&mut self, timeout: Duration) -> BoundedPrewarmJoin {
        self.request_stop();
        let Some(handle) = self.join_handle.take() else {
            return BoundedPrewarmJoin {
                stats: PrewarmStats::default(),
                timed_out: false,
            };
        };
        let deadline = Instant::now() + timeout;
        while !handle.is_finished() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(2));
        }
        if handle.is_finished() {
            return BoundedPrewarmJoin {
                stats: handle.join().unwrap_or_else(|_| PrewarmStats {
                    error: Some("prewarmThreadPanicked".to_string()),
                    ..PrewarmStats::default()
                }),
                timed_out: false,
            };
        }
        drop(handle);
        BoundedPrewarmJoin {
            stats: PrewarmStats {
                error: Some("prewarmWorkerStopTimeout".to_string()),
                ..PrewarmStats::default()
            },
            timed_out: true,
        }
    }

    fn stop_worker(&mut self, reason: &str) -> Value {
        let stats = self.join_worker();

        json!({
            "sidecar": SIDECAR_NAME,
            "stopped": true,
            "prewarmId": self.prewarm_id,
            "reason": reason,
            "source": self.source,
            "totalBlocksObserved": stats.total_blocks_observed,
            "totalAudioFramesObserved": stats.total_audio_frames_observed,
            "bufferedBlocks": stats.buffered_blocks,
            "bufferedAudioFrames": stats.buffered_audio_frames,
            "bufferedPayloadBytes": stats.buffered_payload_bytes,
            "prewarmError": stats.error,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }

    fn demote_promoted_capture(
        &mut self,
        stream_id: &str,
        reason: &str,
        capture_started_at: Instant,
    ) -> Result<Value, String> {
        let (reply_tx, reply_rx) = mpsc::channel();
        self.control_tx
            .send(PrewarmWorkerCommand::DemoteToPrewarm(reply_tx))
            .map_err(|_| "prewarmDemoteWorkerDisconnected".to_string())?;
        self.signal_worker();
        let capture_stats = reply_rx
            .recv_timeout(PROMOTED_CAPTURE_STOP_JOIN_TIMEOUT)
            .map_err(|_| "prewarmDemoteTimeout".to_string())?;
        if self.worker_finished() {
            return Err("prewarmDemoteWorkerExited".to_string());
        }
        let new_prewarm_id = Uuid::new_v4().simple().to_string();
        self.prewarm_id = new_prewarm_id.clone();
        let timing_markers = capture_stats.timing_markers_payload();
        let writer_error = capture_stats.error;
        Ok(json!({
            "sidecar": SIDECAR_NAME,
            "stopped": true,
            "demotedToPrewarm": true,
            "prewarmActive": true,
            "prewarmId": new_prewarm_id,
            "nativeEndpointIdHash": self.native_endpoint_id_hash.clone(),
            "endpointSelection": self.endpoint_selection.clone(),
            "streamId": stream_id,
            "reason": reason,
            "source": "wasapi-capture",
            "connected": capture_stats.connected,
            "framesWritten": capture_stats.frames_written,
            "prebufferFramesWritten": capture_stats.prebuffer_frames_written,
            "liveFramesWritten": capture_stats.live_frames_written,
            "bytesWritten": capture_stats.bytes_written,
            "eosWritten": capture_stats.eos_written,
            "audioPreparation": capture_stats.audio_preparation_result,
            "timingMarkers": timing_markers,
            "deferredPrewarmStop": capture_stats.deferred_prewarm_stop,
            "writerError": writer_error,
            "workerStopTimedOut": false,
            "wasapiClientReused": true,
            "handoffMode": "in-place-iaudio-client-demotion",
            "sidecarUptimeMs": capture_started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        }))
    }

    fn stop_promoted_capture(
        &mut self,
        stream_id: &str,
        reason: &str,
        capture_started_at: Instant,
    ) -> Value {
        let bounded_join = self.join_worker_bounded(PROMOTED_CAPTURE_STOP_JOIN_TIMEOUT);
        let mut prewarm_stats = bounded_join.stats;
        let capture_stats =
            prewarm_stats
                .promoted_capture
                .take()
                .unwrap_or_else(|| CaptureWriterStats {
                    error: prewarm_stats
                        .error
                        .clone()
                        .or_else(|| Some("promotedPrewarmCaptureStatsMissing".to_string())),
                    ..CaptureWriterStats::default()
                });
        let (discarded_blocks, discarded_payload_bytes) = self
            .buffer
            .lock()
            .map(|mut buffer| buffer.abort_handoff())
            .unwrap_or((0, 0));
        let timing_markers = capture_stats.timing_markers_payload();
        let writer_error = capture_stats.error.or(prewarm_stats.error);

        json!({
            "sidecar": SIDECAR_NAME,
            "stopped": !bounded_join.timed_out,
            "streamId": stream_id,
            "reason": reason,
            "source": "wasapi-capture",
            "connected": capture_stats.connected,
            "framesWritten": capture_stats.frames_written,
            "prebufferFramesWritten": capture_stats.prebuffer_frames_written,
            "liveFramesWritten": capture_stats.live_frames_written,
            "bytesWritten": capture_stats.bytes_written,
            "eosWritten": capture_stats.eos_written,
            "audioPreparation": capture_stats.audio_preparation_result,
            "timingMarkers": timing_markers,
            "deferredPrewarmStop": capture_stats.deferred_prewarm_stop,
            "writerError": writer_error,
            "workerStopTimedOut": bounded_join.timed_out,
            "discardedHandoffBlocks": discarded_blocks,
            "discardedHandoffPayloadBytes": discarded_payload_bytes,
            "wasapiClientReused": true,
            "handoffMode": "in-place-iaudio-client-promotion",
            "sidecarUptimeMs": capture_started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }

    fn stop_bounded(&mut self, reason: &str, timeout: Duration) -> Value {
        let bounded_join = self.join_worker_bounded(timeout);
        let stats = bounded_join.stats;
        let (discarded_blocks, discarded_payload_bytes) = self
            .buffer
            .lock()
            .map(|mut buffer| buffer.abort_handoff())
            .unwrap_or((0, 0));
        json!({
            "sidecar": SIDECAR_NAME,
            "stopped": !bounded_join.timed_out,
            "prewarmId": self.prewarm_id,
            "reason": reason,
            "source": self.source,
            "totalBlocksObserved": stats.total_blocks_observed,
            "totalAudioFramesObserved": stats.total_audio_frames_observed,
            "bufferedBlocks": stats.buffered_blocks,
            "bufferedAudioFrames": stats.buffered_audio_frames,
            "bufferedPayloadBytes": stats.buffered_payload_bytes,
            "prewarmError": stats.error,
            "workerStopTimedOut": bounded_join.timed_out,
            "discardedHandoffBlocks": discarded_blocks,
            "discardedHandoffPayloadBytes": discarded_payload_bytes,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }

    fn stop(&mut self, reason: &str) -> Value {
        let mut payload = self.stop_worker(reason);
        let (discarded_blocks, discarded_payload_bytes) = self
            .buffer
            .lock()
            .map(|mut buffer| buffer.abort_handoff())
            .unwrap_or((0, 0));
        if let Value::Object(root) = &mut payload {
            root.insert(
                "discardedHandoffBlocks".to_string(),
                Value::from(discarded_blocks),
            );
            root.insert(
                "discardedHandoffPayloadBytes".to_string(),
                Value::from(discarded_payload_bytes),
            );
        }
        payload
    }

    fn stop_and_finish_handoff(&mut self, reason: &str) -> FinishedPrewarmHandoff {
        let mut payload = self.stop_worker(reason);
        let tail_blocks = match self.buffer.lock() {
            Ok(mut buffer) => buffer.finish_handoff().map_err(str::to_string),
            Err(_) => Err("prewarmBufferLockPoisoned".to_string()),
        };
        let (tail_block_count, tail_payload_bytes) = tail_blocks
            .as_ref()
            .map(|blocks| {
                (
                    blocks.len() as u64,
                    blocks.iter().map(|block| block.len() as u64).sum::<u64>(),
                )
            })
            .unwrap_or((0, 0));
        if let Value::Object(root) = &mut payload {
            root.insert(
                "handoffTailBlocks".to_string(),
                Value::from(tail_block_count),
            );
            root.insert(
                "handoffTailPayloadBytes".to_string(),
                Value::from(tail_payload_bytes),
            );
        }
        (payload, tail_blocks)
    }

    fn stop_and_finish_handoff_bounded(
        &mut self,
        reason: &str,
        timeout: Duration,
    ) -> FinishedPrewarmHandoff {
        let bounded_join = self.join_worker_bounded(timeout);
        let stats = bounded_join.stats;
        // Never detach a still-writing worker and then claim its tail is
        // complete. On timeout the capture fails closed; the already-requested
        // Stop and process-level cleanup reclaim the detached worker later.
        let tail_blocks = if bounded_join.timed_out {
            Err("prewarmWorkerStopTimeout".to_string())
        } else {
            match self.buffer.lock() {
                Ok(mut buffer) => buffer.finish_handoff().map_err(str::to_string),
                Err(_) => Err("prewarmBufferLockPoisoned".to_string()),
            }
        };
        let (tail_block_count, tail_payload_bytes) = tail_blocks
            .as_ref()
            .map(|blocks| {
                (
                    blocks.len() as u64,
                    blocks.iter().map(|block| block.len() as u64).sum::<u64>(),
                )
            })
            .unwrap_or((0, 0));
        let payload = json!({
            "sidecar": SIDECAR_NAME,
            "stopped": !bounded_join.timed_out,
            "prewarmId": self.prewarm_id,
            "reason": reason,
            "source": self.source,
            "totalBlocksObserved": stats.total_blocks_observed,
            "totalAudioFramesObserved": stats.total_audio_frames_observed,
            "bufferedBlocks": stats.buffered_blocks,
            "bufferedAudioFrames": stats.buffered_audio_frames,
            "bufferedPayloadBytes": stats.buffered_payload_bytes,
            "prewarmError": stats.error,
            "workerStopTimedOut": bounded_join.timed_out,
            "handoffTailBlocks": tail_block_count,
            "handoffTailPayloadBytes": tail_payload_bytes,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        });
        (payload, tail_blocks)
    }

    fn worker_finished(&self) -> bool {
        self.join_handle
            .as_ref()
            .map(|handle| handle.is_finished())
            .unwrap_or(true)
    }

    fn status(&self) -> Value {
        let (
            buffered_blocks,
            buffered_audio_frames,
            buffered_payload_bytes,
            total_blocks_observed,
            last_audio_frame_ago_ms,
        ) = self
            .buffer
            .lock()
            .map(|buffer| {
                (
                    buffer.block_count(),
                    buffer.audio_frame_count(self.block_size),
                    buffer.payload_bytes(),
                    buffer.total_blocks_observed,
                    buffer
                        .last_audio_frame_at
                        .map(|at| at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64),
                )
            })
            .unwrap_or((0, 0, 0, 0, None));
        let worker_finished = self.worker_finished();
        json!({
            "sidecar": SIDECAR_NAME,
            "active": !worker_finished,
            "prewarmId": self.prewarm_id,
            "reason": if worker_finished { "prewarmWorkerFinished" } else { "active" },
            "source": self.source,
            "workerFinished": worker_finished,
            "bufferedBlocks": buffered_blocks,
            "bufferedAudioFrames": buffered_audio_frames,
            "bufferedPayloadBytes": buffered_payload_bytes,
            "totalBlocksObserved": total_blocks_observed,
            "totalAudioFramesObserved": total_blocks_observed.saturating_mul(u64::from(self.block_size)),
            "lastAudioFrameAgoMs": last_audio_frame_ago_ms,
            "sidecarUptimeMs": self.started_at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64,
        })
    }
}

fn stop_deferred_prewarm_session(
    prewarm_session: &mut Option<PrewarmSession>,
    reason: &str,
) -> Option<Value> {
    prewarm_session.take().map(|mut prewarm_session| {
        prewarm_session.stop_bounded(reason, PROMOTED_CAPTURE_STOP_JOIN_TIMEOUT)
    })
}

fn finish_deferred_prewarm_handoff(
    prewarm_session: &mut Option<PrewarmSession>,
    reason: &str,
) -> Option<FinishedPrewarmHandoff> {
    prewarm_session.take().map(|mut prewarm_session| {
        prewarm_session.stop_and_finish_handoff_bounded(reason, PROMOTED_CAPTURE_STOP_JOIN_TIMEOUT)
    })
}

#[derive(Debug, Default)]
struct AdoptedPrewarm {
    prewarm_id: String,
    source: &'static str,
    block_count: u64,
    audio_frame_count: u64,
    payload_bytes: u64,
    blocks: Vec<Vec<u8>>,
    native_endpoint_id_hash: Value,
    endpoint_selection: Value,
    mix_format_payload: Value,
    resampler_payload: Value,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
}

impl AdoptedPrewarm {
    fn append_tail(&mut self, tail_blocks: Vec<Vec<u8>>, block_size: u32) {
        let tail_block_count = tail_blocks.len() as u64;
        let tail_payload_bytes = tail_blocks
            .iter()
            .map(|block| block.len() as u64)
            .sum::<u64>();
        self.block_count = self.block_count.saturating_add(tail_block_count);
        self.audio_frame_count = self
            .audio_frame_count
            .saturating_add(tail_block_count.saturating_mul(u64::from(block_size)));
        self.payload_bytes = self.payload_bytes.saturating_add(tail_payload_bytes);
        self.blocks.extend(tail_blocks);
    }

    fn to_payload(&self, stop_payload: Value) -> Value {
        json!({
            "prewarmId": self.prewarm_id,
            "source": self.source,
            "blocks": self.block_count,
            "audioFrames": self.audio_frame_count,
            "payloadBytes": self.payload_bytes,
            "adopted": self.block_count > 0,
            "stop": stop_payload,
            "nativeEndpointIdHash": self.native_endpoint_id_hash.clone(),
            "endpointSelection": self.endpoint_selection.clone(),
            "mixFormat": self.mix_format_payload.clone(),
            "resampler": self.resampler_payload.clone(),
        })
    }
}

fn adopted_prewarm_payload(adopted_prewarm: Option<&(AdoptedPrewarm, Value)>) -> Value {
    match adopted_prewarm {
        Some((adopted, stop_payload)) => adopted.to_payload(stop_payload.clone()),
        None => json!({
            "adopted": false,
            "prewarmId": Value::Null,
            "blocks": 0,
            "audioFrames": 0,
            "payloadBytes": 0,
        }),
    }
}

fn synthetic_capture_enabled() -> bool {
    env_flag_enabled(env::var(SYNTHETIC_CAPTURE_ENV).ok().as_deref())
}

fn synthetic_signal_enabled() -> bool {
    env_flag_enabled(env::var(SYNTHETIC_SIGNAL_ENV).ok().as_deref())
}

fn validate_synthetic_pcm_fixture_len(fixture_env: &str, byte_len: u64) -> Result<(), String> {
    if byte_len == 0 {
        return Err(format!("{fixture_env} must not be empty"));
    }
    if byte_len > SYNTHETIC_PCM_MAX_BYTES {
        return Err(format!(
            "{fixture_env} exceeds the bounded synthetic PCM size"
        ));
    }
    if !byte_len.is_multiple_of(2) {
        return Err(format!(
            "{fixture_env} must contain aligned signed 16-bit PCM"
        ));
    }
    Ok(())
}

fn load_synthetic_pcm_fixture(request: &CaptureRequest) -> Result<Option<Vec<u8>>, String> {
    if !request.capture_kind.eq_ignore_ascii_case("microphone") {
        return Ok(None);
    }
    let configured = [
        (SYNTHETIC_LIVE_MIC_PCM_ENV, 16_000_u32),
        (SYNTHETIC_MIC_PCM_ENV, 48_000_u32),
    ]
    .into_iter()
    .filter_map(|(fixture_env, sample_rate)| {
        env::var_os(fixture_env)
            .filter(|value| !value.is_empty())
            .map(|path| (fixture_env, sample_rate, path))
    })
    .collect::<Vec<_>>();
    let Some((fixture_env, expected_sample_rate, raw_path)) = configured
        .iter()
        .find(|(_, sample_rate, _)| *sample_rate == request.sample_rate)
        .or_else(|| configured.first())
    else {
        return Ok(None);
    };
    if request.sample_rate != *expected_sample_rate || request.channels != 1 {
        return Err(format!(
            "{fixture_env} requires {expected_sample_rate} Hz mono capture"
        ));
    }
    let path = std::path::PathBuf::from(raw_path);
    if !path.is_absolute() {
        return Err(format!("{fixture_env} must be an absolute path"));
    }
    let metadata =
        std::fs::metadata(&path).map_err(|_| format!("{fixture_env} could not be opened"))?;
    if !metadata.is_file() {
        return Err(format!("{fixture_env} must reference a file"));
    }
    validate_synthetic_pcm_fixture_len(fixture_env, metadata.len())?;
    let payload = std::fs::read(&path).map_err(|_| format!("{fixture_env} could not be read"))?;
    validate_synthetic_pcm_fixture_len(fixture_env, payload.len() as u64)?;
    Ok(Some(payload))
}
