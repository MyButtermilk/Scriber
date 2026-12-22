#[cfg(windows)]
fn write_wasapi_capture_frame(
    pipe_handle: HANDLE,
    request: &CaptureRequest,
    payload: &mut Vec<u8>,
    flags: u16,
    stream_started_micros: u64,
    sequence: &mut u64,
    stats: &mut CaptureWriterStats,
) -> Result<(), String> {
    let bytes_per_frame = usize::from(request.channels).saturating_mul(2);
    if bytes_per_frame == 0 || payload.is_empty() || !payload.len().is_multiple_of(bytes_per_frame)
    {
        return Err("capture PCM payload is not frame-aligned".to_string());
    }
    let frame_count: u32 = (payload.len() / bytes_per_frame)
        .try_into()
        .map_err(|_| "capture PCM frame count overflow".to_string())?;
    let frame_duration_micros = u64::from(request.block_size).saturating_mul(1_000_000)
        / u64::from(request.sample_rate.max(1));
    let timestamp_micros =
        stream_started_micros.saturating_add(sequence.saturating_mul(frame_duration_micros));
    let header = AudioFrameHeader::new(
        payload.len() as u32,
        *sequence,
        timestamp_micros,
        frame_count,
        request.channels,
        flags,
    )
    .map_err(|err| format!("WASAPI frame header failed: {err}"))?;
    // Capture this boundary before potentially blocking on the pipe writer so
    // consumer backpressure is not misattributed to device capture latency.
    let captured_timestamp_ns = query_performance_timestamp_ns();
    let bytes_written = write_capture_frame_bytes(pipe_handle, header, payload)?;
    stats.frames_written = stats.frames_written.saturating_add(1);
    if flags & AUDIO_FRAME_FLAG_PREBUFFER != 0 {
        stats.prebuffer_frames_written = stats.prebuffer_frames_written.saturating_add(1);
    } else {
        stats.live_frames_written = stats.live_frames_written.saturating_add(1);
    }
    stats.bytes_written = stats.bytes_written.saturating_add(bytes_written);
    stats.last_frame_timestamp_micros = Some(timestamp_micros);
    stats.last_audio_frame_captured_timestamp_ns = captured_timestamp_ns;
    // The ordinary Meeting writer owns and reuses a single block. Only the
    // optional preparation worker needs to retain it after a successful write.
    if stats.audio_preparation_worker.is_some() {
        stats.submit_audio_preparation(Arc::new(std::mem::take(payload)));
    }
    *sequence = sequence.saturating_add(1);
    stats.next_sequence = *sequence;
    Ok(())
}

#[cfg(windows)]
fn write_capture_end_of_stream(
    pipe_handle: HANDLE,
    request: &CaptureRequest,
    timestamp_micros: u64,
    sequence: &mut u64,
    stats: &mut CaptureWriterStats,
) -> Result<(), String> {
    if stats.eos_written {
        return Err("captureEndOfStreamAlreadyWritten".to_string());
    }
    let timestamp_micros = stats
        .last_frame_timestamp_micros
        .map_or(timestamp_micros, |last| timestamp_micros.max(last));
    let header = AudioFrameHeader::new(
        0,
        *sequence,
        timestamp_micros,
        0,
        request.channels,
        AUDIO_FRAME_FLAG_END_OF_STREAM,
    )
    .map_err(|error| format!("capture EOS header failed: {error}"))?;
    let bytes_written = write_capture_frame_bytes(pipe_handle, header, &[])?;
    // `DisconnectNamedPipe` discards unread pipe data.  Do not publish a
    // successful terminal EOS until the Python frame-pipe reader has consumed
    // the complete tail and EOS header.  If the reader disappeared, the flush
    // fails (or the outer bounded sidecar-stop timeout terminates this worker)
    // and capture remains fail-closed instead of silently losing audio.
    if unsafe { FlushFileBuffers(pipe_handle) } == 0 {
        return Err(format!(
            "capture frame-pipe EOS delivery failed: {}",
            io::Error::last_os_error()
        ));
    }
    stats.bytes_written = stats.bytes_written.saturating_add(bytes_written);
    stats.last_frame_timestamp_micros = Some(timestamp_micros);
    stats.eos_written = true;
    *sequence = sequence.saturating_add(1);
    stats.next_sequence = *sequence;
    Ok(())
}

fn advance_loopback_frame_deadline(
    previous_deadline: Instant,
    now: Instant,
    frame_interval: Duration,
) -> Instant {
    let scheduled = previous_deadline + frame_interval;
    if scheduled + frame_interval < now {
        now + frame_interval
    } else {
        scheduled
    }
}

#[cfg(windows)]
struct PromotedCaptureState {
    pipe: PromotionPipeHandle,
    request: CaptureRequest,
    started: Instant,
    connect_started: Instant,
    connected: bool,
    stream_started_micros: u64,
    sequence: u64,
    adopted_blocks: Vec<Vec<u8>>,
}

#[cfg(windows)]
fn validate_prewarm_promotion_format(
    prewarm_request: &CaptureRequest,
    capture_request: &CaptureRequest,
) -> Result<(), &'static str> {
    if !capture_request
        .capture_kind
        .eq_ignore_ascii_case("microphone")
    {
        return Err("prewarmPromotionCaptureKindMismatch");
    }
    if prewarm_request.sample_rate != capture_request.sample_rate
        || prewarm_request.channels != capture_request.channels
        || prewarm_request.block_size != capture_request.block_size
    {
        return Err("prewarmPromotionFormatMismatch");
    }
    Ok(())
}

fn validate_in_place_endpoint_hashes(
    prewarm_endpoint_id_hash: &Value,
    current_endpoint_id_hash: &Value,
) -> Result<(), &'static str> {
    let prewarm_hash = prewarm_endpoint_id_hash
        .as_str()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .ok_or("prewarmPromotionEndpointIdentityUnavailable")?;
    let current_hash = current_endpoint_id_hash
        .as_str()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .ok_or("prewarmPromotionEndpointIdentityUnavailable")?;
    if prewarm_hash != current_hash {
        return Err("prewarmPromotionEndpointMismatch");
    }
    Ok(())
}

#[cfg(windows)]
struct RawWasapiPacket {
    bytes: Vec<u8>,
    frames: u32,
    silent: bool,
}

#[cfg(windows)]
struct RawWasapiPrewarmRing {
    packets: VecDeque<RawWasapiPacket>,
    total_frames: u64,
    max_frames: u64,
    bytes_per_frame: usize,
    recycle: Vec<Vec<u8>>,
}

#[cfg(windows)]
impl RawWasapiPrewarmRing {
    fn new(mix_format: &WasapiMixFormat, prebuffer_ms: u32) -> Self {
        let bytes_per_frame = usize::from(mix_format.channels)
            .saturating_mul(usize::from(mix_format.bits_per_sample / 8));
        // Keep prebuffer_ms + 180 ms headroom so one-shot conversion on
        // promotion always fills the full prebuffer window with minimal RAM.
        let window_ms = u64::from(prebuffer_ms).saturating_add(180);
        let max_frames = (u64::from(mix_format.sample_rate.max(1)).saturating_mul(window_ms)) / 1000;
        Self {
            packets: VecDeque::with_capacity(16),
            total_frames: 0,
            max_frames: max_frames.max(1),
            bytes_per_frame: bytes_per_frame.max(1),
            recycle: Vec::with_capacity(8),
        }
    }

    fn clear(&mut self) {
        while let Some(pkt) = self.packets.pop_front() {
            if self.recycle.len() < 8 {
                self.recycle.push(pkt.bytes);
            }
        }
        self.total_frames = 0;
    }

    fn push_packet(&mut self, data_ptr: *const u8, frames: u32, silent: bool) {
        if frames == 0 {
            return;
        }
        let byte_len = (frames as usize).saturating_mul(self.bytes_per_frame);
        let mut buf = self.recycle.pop().unwrap_or_default();
        buf.clear();
        if !silent && !data_ptr.is_null() && byte_len > 0 {
            let src = unsafe { std::slice::from_raw_parts(data_ptr, byte_len) };
            buf.extend_from_slice(src);
        }
        self.total_frames = self.total_frames.saturating_add(u64::from(frames));
        self.packets.push_back(RawWasapiPacket {
            bytes: buf,
            frames,
            silent,
        });
        while self.packets.len() > 1
            && self
                .total_frames
                .saturating_sub(u64::from(self.packets.front().map_or(0, |p| p.frames)))
                >= self.max_frames
        {
            if let Some(evicted) = self.packets.pop_front() {
                self.total_frames = self.total_frames.saturating_sub(u64::from(evicted.frames));
                if self.recycle.len() < 8 {
                    self.recycle.push(evicted.bytes);
                }
            }
        }
    }

    fn flush_into_converter(
        &mut self,
        converter: &mut WasapiPcmConverter,
        buffer: &Arc<Mutex<PrewarmBuffer>>,
        request: &CaptureRequest,
        stats: &mut PrewarmStats,
    ) -> Result<(), String> {
        if self.packets.is_empty() {
            return Ok(());
        }
        let mut converted_blocks: Vec<Vec<u8>> = Vec::new();
        while let Some(pkt) = self.packets.pop_front() {
            self.total_frames = self.total_frames.saturating_sub(u64::from(pkt.frames));
            let ptr = if pkt.silent || pkt.bytes.is_empty() {
                null()
            } else {
                pkt.bytes.as_ptr()
            };
            let blocks = converter.push_packet(ptr, pkt.frames, pkt.silent)?;
            converted_blocks.extend(blocks);
            if self.recycle.len() < 8 {
                self.recycle.push(pkt.bytes);
            }
        }
        if !converted_blocks.is_empty() {
            let mut guard = buffer
                .lock()
                .map_err(|_| "prewarmBufferLockPoisoned".to_string())?;
            for payload in converted_blocks {
                guard.push(payload).map_err(str::to_string)?;
            }
            stats.buffered_blocks = guard.block_count();
            stats.buffered_audio_frames = guard.audio_frame_count(request.block_size);
            stats.buffered_payload_bytes = guard.payload_bytes();
        }
        Ok(())
    }
}

#[cfg(windows)]
struct WasapiPrewarmPumpContext<'a> {
    request: &'a CaptureRequest,
    control_rx: &'a mpsc::Receiver<PrewarmWorkerCommand>,
    audio_event: Option<&'a Win32WakeEvent>,
    wake_event: Option<&'a Win32WakeEvent>,
    prewarm_endpoint_id_hash: &'a Value,
    audio_client: &'a IAudioClient,
    capture_client: &'a IAudioCaptureClient,
    mix_format: WasapiMixFormat,
    actual_buffer_frames: u32,
    stats: &'a mut PrewarmStats,
    buffer: Arc<Mutex<PrewarmBuffer>>,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
    native_stopped: &'a mut bool,
}

/// Drain well before the WASAPI buffer is full, whatever size Windows granted.
fn prewarm_idle_poll_ms(buffer_frames: u32, sample_rate: u32) -> u32 {
    if buffer_frames == 0 || sample_rate == 0 {
        return 5;
    }
    let buffer_ms = (u64::from(buffer_frames) * 1000) / u64::from(sample_rate);
    (buffer_ms / 3).clamp(5, 150) as u32
}

/// Counts whole output blocks across idle batches that can be shorter than one
/// block. Dropping the rest made a healthy microphone look stalled.
#[derive(Default)]
struct IdleBlockProgress {
    scaled_remainder: u64,
    output_frame_remainder: u64,
}

impl IdleBlockProgress {
    fn advance(&mut self, mix_frames: u64, output_rate: u64, mix_rate: u64, block: u64) -> u64 {
        let scaled = self
            .scaled_remainder
            .saturating_add(mix_frames.saturating_mul(output_rate));
        self.scaled_remainder = scaled % mix_rate;
        let output_frames = self.output_frame_remainder.saturating_add(scaled / mix_rate);
        self.output_frame_remainder = output_frames % block;
        output_frames / block
    }
}

#[cfg(windows)]
fn pump_wasapi_prewarm(context: WasapiPrewarmPumpContext<'_>) -> Result<(), String> {
    let WasapiPrewarmPumpContext {
        request,
        control_rx,
        audio_event,
        wake_event,
        prewarm_endpoint_id_hash,
        audio_client,
        capture_client,
        mix_format,
        actual_buffer_frames,
        stats,
        buffer,
        microphone_channel_selection,
        native_stopped,
    } = context;
    let idle_poll_ms = prewarm_idle_poll_ms(actual_buffer_frames, mix_format.sample_rate);
    let mut raw_ring = RawWasapiPrewarmRing::new(&mix_format, request.prebuffer_ms);
    let mix_sample_rate = u64::from(mix_format.sample_rate.max(1));
    let output_sample_rate = u64::from(request.sample_rate.max(1));
    let block_size_u64 = u64::from(request.block_size.max(1));
    let bytes_per_out_block =
        block_size_u64.saturating_mul(u64::from(request.channels.max(1)) * 2);
    let mut idle_progress = IdleBlockProgress::default();
    let mut converter = WasapiPcmConverter::with_channel_selection(
        mix_format,
        request,
        microphone_channel_selection,
    );
    let mut promotion_state: Option<PromotedCaptureState> = None;
    let mut stop_requested = false;
    let result = (|| -> Result<(), String> {
        loop {
            while !stop_requested {
                match control_rx.try_recv() {
                    Ok(PrewarmWorkerCommand::Stop) | Err(TryRecvError::Disconnected) => {
                        unsafe { audio_client.Stop() }
                            .map_err(|error| format!("WASAPI Stop failed: {error}"))?;
                        *native_stopped = true;
                        stop_requested = true;
                        let needs_flush = buffer
                            .lock()
                            .map(|guard| guard.has_active_handoff())
                            .unwrap_or(false);
                        if needs_flush {
                            raw_ring.flush_into_converter(
                                &mut converter,
                                &buffer,
                                request,
                                stats,
                            )?;
                        } else {
                            raw_ring.clear();
                        }
                        break;
                    }
                    Ok(PrewarmWorkerCommand::Promote(promotion)) => {
                        let PrewarmPromotionRequest {
                            pipe,
                            request: capture_request,
                            current_endpoint_id_hash,
                            decision,
                            accepted_tx,
                        } = *promotion;
                        if promotion_state.is_some() {
                            let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                "prewarmPromotionAlreadyStarted",
                                PrewarmPromotionFallback::Abort,
                            )));
                            continue;
                        }
                        if let Err(reason) =
                            validate_prewarm_promotion_format(request, &capture_request)
                        {
                            let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                reason,
                                PrewarmPromotionFallback::ColdWithOverlap,
                            )));
                            continue;
                        }
                        if let Err(reason) = validate_in_place_endpoint_hashes(
                            prewarm_endpoint_id_hash,
                            &current_endpoint_id_hash,
                        ) {
                            let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                reason,
                                PrewarmPromotionFallback::ColdWithOverlap,
                            )));
                            continue;
                        }
                        let mut promoted_capture_stats = CaptureWriterStats {
                            deferred_prewarm_stop: Some(json!({
                                "stopped": false,
                                "reason": "promotedInPlace",
                                "physicalClientReused": true,
                            })),
                            ..CaptureWriterStats::default()
                        };
                        promoted_capture_stats.start_audio_preparation(&capture_request);
                        // This is the single ownership boundary. A caller that
                        // timed out and changed PENDING to CANCELLED wins before
                        // any rolling audio leaves the prewarm buffer. Once this
                        // CAS succeeds the caller is forbidden from launching a
                        // replacement capture.
                        if !decision.try_accept() {
                            let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                "prewarmPromotionCancelledBeforeHandoff",
                                PrewarmPromotionFallback::AdoptWithOverlap,
                            )));
                            continue;
                        }

                        // Drain any WASAPI packets currently waiting in the
                        // kernel buffer into raw_ring, then convert the rolling
                        // prebuffer window once (~0.15 ms) before handoff.
                        while let Ok(frames) = unsafe { capture_client.GetNextPacketSize() } {
                            if frames == 0 {
                                break;
                            }
                            let mut data_ptr: *mut u8 = null_mut();
                            let mut frames_to_read = 0_u32;
                            let mut flags = 0_u32;
                            if unsafe {
                                capture_client.GetBuffer(
                                    &mut data_ptr,
                                    &mut frames_to_read,
                                    &mut flags,
                                    None,
                                    None,
                                )
                            }
                            .is_err()
                            {
                                break;
                            }
                            let silent = flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32 != 0;
                            raw_ring.push_packet(data_ptr.cast_const(), frames_to_read, silent);
                            let _ = unsafe { capture_client.ReleaseBuffer(frames_to_read) };
                        }
                        if let Err(reason) = raw_ring.flush_into_converter(
                            &mut converter,
                            &buffer,
                            request,
                            stats,
                        ) {
                            let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                reason,
                                PrewarmPromotionFallback::Abort,
                            )));
                            continue;
                        }

                        let adopted_blocks = match buffer.lock() {
                            Ok(mut buffer) => match buffer.begin_handoff() {
                                Ok(blocks) => blocks,
                                Err(reason) => {
                                    let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                        reason,
                                        PrewarmPromotionFallback::Abort,
                                    )));
                                    continue;
                                }
                            },
                            Err(_) => {
                                let _ = accepted_tx.send(Err(PrewarmPromotionFailure::new(
                                    "prewarmBufferLockPoisoned",
                                    PrewarmPromotionFallback::Abort,
                                )));
                                continue;
                            }
                        };
                        let accepted = PrewarmPromotionAccepted {
                            blocks: adopted_blocks.len() as u64,
                            audio_frames: (adopted_blocks.len() as u64)
                                .saturating_mul(u64::from(request.block_size)),
                            payload_bytes: adopted_blocks
                                .iter()
                                .map(|block| block.len() as u64)
                                .sum(),
                        };
                        let promoted_state = PromotedCaptureState {
                            pipe,
                            started: capture_request.clock_origin.unwrap_or_else(Instant::now),
                            connect_started: Instant::now(),
                            connected: false,
                            stream_started_micros: 0,
                            sequence: 0,
                            request: capture_request,
                            adopted_blocks,
                        };
                        if accepted_tx.send(Ok(accepted)).is_err() {
                            // The caller disappeared after ACCEPTED but before it
                            // obtained ownership. Restore the exact snapshot and
                            // any tail accumulated under the handoff marker, then
                            // continue the original prewarm stream.
                            buffer
                                .lock()
                                .map_err(|_| "prewarmBufferLockPoisoned".to_string())?
                                .restore_handoff_snapshot(promoted_state.adopted_blocks);
                            continue;
                        }
                        stats.promoted_capture = Some(promoted_capture_stats);
                        promotion_state = Some(promoted_state);
                    }
                    Ok(PrewarmWorkerCommand::DemoteToPrewarm(reply_tx)) => {
                        if let Some(mut state) = promotion_state.take() {
                            // Drain any buffered WASAPI packets already captured before stop.
                            let mut drain_error: Option<String> = None;
                            loop {
                                let frames = match unsafe { capture_client.GetNextPacketSize() } {
                                    Ok(0) => break,
                                    Ok(frames) => frames,
                                    Err(err) => {
                                        drain_error =
                                            Some(format!("demoteGetNextPacketSizeFailed: {err}"));
                                        break;
                                    }
                                };
                                let _ = frames;
                                let mut data_ptr: *mut u8 = null_mut();
                                let mut frames_to_read = 0_u32;
                                let mut flags = 0_u32;
                                if let Err(err) = unsafe {
                                    capture_client.GetBuffer(
                                        &mut data_ptr,
                                        &mut frames_to_read,
                                        &mut flags,
                                        None,
                                        None,
                                    )
                                } {
                                    drain_error = Some(format!("demoteGetBufferFailed: {err}"));
                                    break;
                                }
                                let silent = flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32 != 0;
                                let blocks = converter.push_packet(
                                    data_ptr.cast_const(),
                                    frames_to_read,
                                    silent,
                                );
                                let release_res =
                                    unsafe { capture_client.ReleaseBuffer(frames_to_read) };
                                if let Err(err) = release_res {
                                    drain_error = Some(format!("demoteReleaseBufferFailed: {err}"));
                                    break;
                                }
                                match blocks {
                                    Ok(blocks) => {
                                        if state.connected {
                                            if let Some(capture_stats) =
                                                stats.promoted_capture.as_mut()
                                            {
                                                for mut payload in blocks {
                                                    if let Err(err) = write_wasapi_capture_frame(
                                                        state.pipe.raw(),
                                                        &state.request,
                                                        &mut payload,
                                                        0,
                                                        state.stream_started_micros,
                                                        &mut state.sequence,
                                                        capture_stats,
                                                    ) {
                                                        drain_error = Some(err);
                                                        break;
                                                    }
                                                }
                                                if drain_error.is_some() {
                                                    break;
                                                }
                                            }
                                        }
                                    }
                                    Err(err) => {
                                        drain_error = Some(err);
                                        break;
                                    }
                                }
                            }
                            if let (Some(err), Some(capture_stats)) =
                                (drain_error, stats.promoted_capture.as_mut())
                            {
                                if capture_stats.error.is_none() {
                                    capture_stats.error = Some(err);
                                }
                            }
                            if state.connected {
                                if let Some(mut payload) = converter.drain_partial_block() {
                                    if let Some(capture_stats) = stats.promoted_capture.as_mut() {
                                        if capture_stats.error.is_none() {
                                            if let Err(err) = write_wasapi_capture_frame(
                                                state.pipe.raw(),
                                                &state.request,
                                                &mut payload,
                                                0,
                                                state.stream_started_micros,
                                                &mut state.sequence,
                                                capture_stats,
                                            ) {
                                                capture_stats.error = Some(err);
                                            }
                                        }
                                    }
                                }
                                if let Some(capture_stats) = stats.promoted_capture.as_mut() {
                                    capture_stats.capture_stopped_timestamp_ns =
                                        query_performance_timestamp_ns();
                                    let timestamp_micros = state
                                        .started
                                        .elapsed()
                                        .as_micros()
                                        .min(u128::from(u64::MAX))
                                        as u64;
                                    if let Err(err) = write_capture_end_of_stream(
                                        state.pipe.raw(),
                                        &state.request,
                                        timestamp_micros,
                                        &mut state.sequence,
                                        capture_stats,
                                    ) {
                                        if capture_stats.error.is_none() {
                                            capture_stats.error = Some(err);
                                        }
                                    }
                                }
                                unsafe {
                                    DisconnectNamedPipe(state.pipe.raw());
                                }
                            }
                            let mut capture_stats =
                                stats.promoted_capture.take().unwrap_or_default();
                            let capture_succeeded =
                                capture_stats.error.is_none() && capture_stats.eos_written;
                            capture_stats.finish_audio_preparation(capture_succeeded);
                            if let Ok(mut buf) = buffer.lock() {
                                let _ = buf.abort_handoff();
                            }
                            raw_ring.clear();
                            idle_progress = IdleBlockProgress::default();
                            drop(state);
                            let _ = reply_tx.send(capture_stats);
                        } else {
                            let _ = reply_tx.send(CaptureWriterStats {
                                error: Some("noActivePromotedCapture".to_string()),
                                ..CaptureWriterStats::default()
                            });
                        }
                    }
                    Err(TryRecvError::Empty) => break,
                }
            }

            if let Some(state) = promotion_state.as_mut() {
                if !state.connected {
                    if state.connect_started.elapsed() >= FRAME_PIPE_CONNECT_TIMEOUT {
                        return Err(format!(
                            "audio frame pipe client did not connect within {} ms",
                            FRAME_PIPE_CONNECT_TIMEOUT.as_millis()
                        ));
                    }
                    if poll_frame_pipe_client(state.pipe.raw())? {
                        state.connected = true;
                        state.stream_started_micros = state
                            .started
                            .elapsed()
                            .as_micros()
                            .min(u128::from(u64::MAX))
                            as u64;
                        let tail_blocks = buffer
                            .lock()
                            .map_err(|_| "prewarmBufferLockPoisoned".to_string())?
                            .finish_handoff()
                            .map_err(str::to_string)?;
                        state.adopted_blocks.extend(tail_blocks);
                        let capture_stats = stats
                            .promoted_capture
                            .as_mut()
                            .ok_or_else(|| "promotedCaptureStatsMissing".to_string())?;
                        capture_stats.connected = true;
                        write_adopted_prebuffer_blocks(
                            state.pipe.raw(),
                            &state.request,
                            &mut state.adopted_blocks,
                            state.started,
                            &mut state.sequence,
                            capture_stats,
                        )?;
                    }
                }
            }

            let mut packet_frames = unsafe { capture_client.GetNextPacketSize() }
                .map_err(|err| format!("WASAPI GetNextPacketSize failed: {err}"))?;
            if packet_frames == 0 {
                if stop_requested {
                    if let Some(mut payload) = converter.drain_partial_block() {
                        if let Some(state) =
                            promotion_state.as_mut().filter(|state| state.connected)
                        {
                            let capture_stats = stats
                                .promoted_capture
                                .as_mut()
                                .ok_or_else(|| "promotedCaptureStatsMissing".to_string())?;
                            write_wasapi_capture_frame(
                                state.pipe.raw(),
                                &state.request,
                                &mut payload,
                                0,
                                state.stream_started_micros,
                                &mut state.sequence,
                                capture_stats,
                            )?;
                        }
                    }
                    return Ok(());
                }
                let awaiting_pipe = promotion_state
                    .as_ref()
                    .is_some_and(|state| !state.connected);
                let idle_unpromoted = promotion_state.is_none()
                    && !buffer
                        .lock()
                        .map(|guard| guard.has_active_handoff())
                        .unwrap_or(false);
                let mut wait_handles: [HANDLE; 2] = [null_mut(), null_mut()];
                let mut handle_count: u32 = 0;
                // While idle and unpromoted, wait ONLY on wake_event and drain at
                // a third of the real WASAPI buffer (about 7 wakes/sec instead of
                // 100 Hz audio_event wakes). wake_event wakes Promote/Stop in
                // < 0.1 ms.
                if !idle_unpromoted {
                    if let Some(ev) = audio_event {
                        wait_handles[handle_count as usize] = ev.raw();
                        handle_count += 1;
                    }
                }
                if let Some(ev) = wake_event {
                    wait_handles[handle_count as usize] = ev.raw();
                    handle_count += 1;
                }
                if handle_count > 0 {
                    let wait_ms: u32 = if awaiting_pipe {
                        1
                    } else if idle_unpromoted {
                        idle_poll_ms
                    } else if audio_event.is_some() {
                        50
                    } else {
                        10
                    };
                    unsafe {
                        WaitForMultipleObjects(handle_count, wait_handles.as_ptr(), 0, wait_ms);
                    }
                } else {
                    thread::sleep(Duration::from_millis(if awaiting_pipe {
                        1
                    } else if idle_unpromoted {
                        u64::from(idle_poll_ms)
                    } else {
                        10
                    }));
                }
                continue;
            }

            let idle_raw_mode = !stop_requested
                && promotion_state.is_none()
                && !buffer
                    .lock()
                    .map(|guard| guard.has_active_handoff())
                    .unwrap_or(false);
            if !idle_raw_mode && !raw_ring.packets.is_empty() {
                raw_ring.flush_into_converter(&mut converter, &buffer, request, stats)?;
            }
            let mut batch_idle_mix_frames: u64 = 0;

            while packet_frames > 0 {
                let mut data_ptr: *mut u8 = null_mut();
                let mut frames_to_read = 0_u32;
                let mut flags = 0_u32;
                unsafe {
                    capture_client
                        .GetBuffer(&mut data_ptr, &mut frames_to_read, &mut flags, None, None)
                        .map_err(|err| format!("WASAPI GetBuffer failed: {err}"))?;
                }
                let silent = flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32 != 0;
                if idle_raw_mode {
                    raw_ring.push_packet(data_ptr.cast_const(), frames_to_read, silent);
                    batch_idle_mix_frames =
                        batch_idle_mix_frames.saturating_add(u64::from(frames_to_read));
                    let release_result = unsafe { capture_client.ReleaseBuffer(frames_to_read) };
                    release_result.map_err(|err| format!("WASAPI ReleaseBuffer failed: {err}"))?;
                } else {
                    let blocks = converter.push_packet(data_ptr.cast_const(), frames_to_read, silent);
                    let release_result = unsafe { capture_client.ReleaseBuffer(frames_to_read) };
                    release_result.map_err(|err| format!("WASAPI ReleaseBuffer failed: {err}"))?;
                    for mut payload in blocks? {
                        stats.total_blocks_observed = stats.total_blocks_observed.saturating_add(1);
                        stats.total_audio_frames_observed = stats
                            .total_audio_frames_observed
                            .saturating_add(u64::from(request.block_size));
                        if let Some(state) = promotion_state.as_mut().filter(|state| state.connected) {
                            let capture_stats = stats
                                .promoted_capture
                                .as_mut()
                                .ok_or_else(|| "promotedCaptureStatsMissing".to_string())?;
                            write_wasapi_capture_frame(
                                state.pipe.raw(),
                                &state.request,
                                &mut payload,
                                0,
                                state.stream_started_micros,
                                &mut state.sequence,
                                capture_stats,
                            )?;
                        } else {
                            match buffer.lock() {
                                Ok(mut buffer) => {
                                    buffer.push(payload).map_err(str::to_string)?;
                                    stats.buffered_blocks = buffer.block_count();
                                    stats.buffered_audio_frames =
                                        buffer.audio_frame_count(request.block_size);
                                    stats.buffered_payload_bytes = buffer.payload_bytes();
                                }
                                Err(_) => {
                                    return Err("prewarmBufferLockPoisoned".to_string());
                                }
                            }
                        }
                    }
                }
                packet_frames = unsafe { capture_client.GetNextPacketSize() }
                    .map_err(|err| format!("WASAPI GetNextPacketSize failed: {err}"))?;
            }

            if idle_raw_mode && batch_idle_mix_frames > 0 {
                let observed_blocks = idle_progress.advance(
                    batch_idle_mix_frames,
                    output_sample_rate,
                    mix_sample_rate,
                    block_size_u64,
                );
                let buffered_out_frames =
                    raw_ring.total_frames.saturating_mul(output_sample_rate) / mix_sample_rate;
                let buffered_blocks = buffered_out_frames / block_size_u64;
                let buffered_bytes = buffered_blocks.saturating_mul(bytes_per_out_block);
                stats.total_blocks_observed =
                    stats.total_blocks_observed.saturating_add(observed_blocks);
                stats.total_audio_frames_observed = stats
                    .total_audio_frames_observed
                    .saturating_add(observed_blocks.saturating_mul(block_size_u64));
                if let Ok(mut guard) = buffer.lock() {
                    guard.note_idle_progress(observed_blocks, buffered_blocks, buffered_bytes);
                    stats.buffered_blocks = guard.block_count();
                    stats.buffered_audio_frames = guard.audio_frame_count(request.block_size);
                    stats.buffered_payload_bytes = guard.payload_bytes();
                }
            }
        }
    })();

    if let Some(mut state) = promotion_state.take() {
        if let Err(reason) = &result {
            if let Some(capture_stats) = stats.promoted_capture.as_mut() {
                capture_stats.error = Some(reason.clone());
            }
        }
        if state.connected {
            if result.is_ok() {
                if let Some(capture_stats) = stats.promoted_capture.as_mut() {
                    capture_stats.capture_stopped_timestamp_ns = query_performance_timestamp_ns();
                }
                let timestamp_micros = state
                    .started
                    .elapsed()
                    .as_micros()
                    .min(u128::from(u64::MAX)) as u64;
                if let Some(capture_stats) = stats.promoted_capture.as_mut() {
                    if let Err(error) = write_capture_end_of_stream(
                        state.pipe.raw(),
                        &state.request,
                        timestamp_micros,
                        &mut state.sequence,
                        capture_stats,
                    ) {
                        capture_stats.error = Some(error);
                    }
                }
            }
            unsafe {
                DisconnectNamedPipe(state.pipe.raw());
            }
        }
        if let Some(capture_stats) = stats.promoted_capture.as_mut() {
            let capture_succeeded =
                result.is_ok() && capture_stats.error.is_none() && capture_stats.eos_written;
            capture_stats.finish_audio_preparation(capture_succeeded);
        }
        // PromotionPipeHandle closes the OS handle here.  Do not flush: a
        // disconnected or stalled client must never make stop/rollback wait
        // without a bound.
    }
    result
}

#[cfg(windows)]
unsafe fn wasapi_endpoint_id_hash(device: &windows::Win32::Media::Audio::IMMDevice) -> Value {
    match unsafe { wasapi_endpoint_id_hash_string(device) } {
        Some(hash) => Value::String(hash),
        None => Value::Null,
    }
}

#[cfg(windows)]
unsafe fn wasapi_endpoint_id_hash_string(
    device: &windows::Win32::Media::Audio::IMMDevice,
) -> Option<String> {
    let id = unsafe { device.GetId() }.ok();
    let id = id?;
    let text = unsafe { id.to_string() }.unwrap_or_default();
    unsafe {
        CoTaskMemFree(Some(id.as_ptr().cast::<c_void>()));
    }
    if text.is_empty() {
        None
    } else {
        Some(hash_sensitive_identifier(&text))
    }
}

#[cfg(windows)]
unsafe fn wasapi_mix_format_from_ptr(
    format_ptr: *const WAVEFORMATEX,
) -> Result<WasapiMixFormat, String> {
    if format_ptr.is_null() {
        return Err("GetMixFormat returned null".to_string());
    }
    let base = unsafe { std::ptr::read_unaligned(format_ptr) };
    let format_tag = base.wFormatTag;
    let channels = base.nChannels;
    let sample_rate = base.nSamplesPerSec;
    let average_bytes_per_second = base.nAvgBytesPerSec;
    let block_align = base.nBlockAlign;
    let bits_per_sample = base.wBitsPerSample;
    let extra_size = base.cbSize;
    if channels == 0 || sample_rate == 0 || block_align == 0 {
        return Err(format!(
            "invalid WASAPI mix format: channels={channels}, sampleRate={sample_rate}, blockAlign={block_align}"
        ));
    }

    let mut sample_format = match format_tag {
        tag if tag == WAVE_FORMAT_PCM as u16 && bits_per_sample == 16 => {
            Some(WasapiSampleFormat::Pcm16)
        }
        tag if tag == WAVE_FORMAT_PCM as u16 && bits_per_sample == 32 => {
            Some(WasapiSampleFormat::Pcm32)
        }
        tag if tag == WAVE_FORMAT_IEEE_FLOAT_TAG && bits_per_sample == 32 => {
            Some(WasapiSampleFormat::Float32)
        }
        _ => None,
    };

    if format_tag == WAVE_FORMAT_EXTENSIBLE_TAG && extra_size >= 22 {
        let extensible =
            unsafe { std::ptr::read_unaligned(format_ptr.cast::<WAVEFORMATEXTENSIBLE>()) };
        let sub_format = extensible.SubFormat;
        sample_format = if sub_format == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT && bits_per_sample == 32 {
            Some(WasapiSampleFormat::Float32)
        } else if sub_format == KSDATAFORMAT_SUBTYPE_PCM && bits_per_sample == 16 {
            Some(WasapiSampleFormat::Pcm16)
        } else if sub_format == KSDATAFORMAT_SUBTYPE_PCM && bits_per_sample == 32 {
            Some(WasapiSampleFormat::Pcm32)
        } else {
            None
        };
    }

    let Some(sample_format) = sample_format else {
        return Err(format!(
            "unsupported WASAPI mix format: tag={format_tag}, bitsPerSample={bits_per_sample}, extraSize={extra_size}"
        ));
    };

    Ok(WasapiMixFormat {
        format_tag,
        channels,
        sample_rate,
        average_bytes_per_second,
        block_align,
        bits_per_sample,
        extra_size,
        sample_format,
    })
}

#[cfg(windows)]
fn wait_for_pipe_client(pipe_handle: HANDLE, stop_rx: &mpsc::Receiver<()>) -> Result<(), String> {
    wait_for_pipe_client_with_timeout(
        pipe_handle,
        stop_rx,
        FRAME_PIPE_CONNECT_TIMEOUT,
        FramePipePostConnectMode::PreserveNonBlocking,
    )
}

#[cfg(windows)]
fn poll_frame_pipe_client(pipe_handle: HANDLE) -> Result<bool, String> {
    let connected = unsafe { ConnectNamedPipe(pipe_handle, null_mut()) };
    if connected != 0 {
        finish_frame_pipe_connect(pipe_handle, FramePipePostConnectMode::PreserveNonBlocking)?;
        return Ok(true);
    }
    let error = unsafe { GetLastError() };
    if error == ERROR_PIPE_CONNECTED {
        finish_frame_pipe_connect(pipe_handle, FramePipePostConnectMode::PreserveNonBlocking)?;
        return Ok(true);
    }
    if error == ERROR_PIPE_LISTENING {
        return Ok(false);
    }
    Err(format!(
        "ConnectNamedPipe failed for audio frame pipe: {error}"
    ))
}

#[cfg(windows)]
fn wait_for_meeting_output_pipe_client(
    pipe_handle: HANDLE,
    stop_rx: &mpsc::Receiver<()>,
) -> Result<(), String> {
    wait_for_pipe_client_with_timeout(
        pipe_handle,
        stop_rx,
        FRAME_PIPE_CONNECT_TIMEOUT,
        FramePipePostConnectMode::SwitchToBlocking,
    )
}

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum FramePipePostConnectMode {
    PreserveNonBlocking,
    SwitchToBlocking,
}

#[cfg(windows)]
fn wait_for_pipe_client_with_timeout(
    pipe_handle: HANDLE,
    stop_rx: &mpsc::Receiver<()>,
    timeout: Duration,
    post_connect_mode: FramePipePostConnectMode,
) -> Result<(), String> {
    let started = Instant::now();
    loop {
        match stop_rx.try_recv() {
            Ok(()) | Err(TryRecvError::Disconnected) => {
                return Err("audio frame pipe stopped before client connected".to_string())
            }
            Err(TryRecvError::Empty) => {}
        }
        if started.elapsed() >= timeout {
            return Err(format!(
                "audio frame pipe client did not connect within {} ms",
                timeout.as_millis()
            ));
        }
        let connected = unsafe { ConnectNamedPipe(pipe_handle, null_mut()) };
        if connected != 0 {
            return finish_frame_pipe_connect(pipe_handle, post_connect_mode);
        }
        let err = unsafe { GetLastError() };
        if err == ERROR_PIPE_CONNECTED {
            return finish_frame_pipe_connect(pipe_handle, post_connect_mode);
        }
        if err == ERROR_PIPE_LISTENING {
            thread::sleep(Duration::from_millis(10));
            continue;
        }
        return Err(format!(
            "ConnectNamedPipe failed for audio frame pipe: {err}"
        ));
    }
}

#[cfg(windows)]
fn finish_frame_pipe_connect(
    pipe_handle: HANDLE,
    post_connect_mode: FramePipePostConnectMode,
) -> Result<(), String> {
    let Some(mode) = frame_pipe_wait_mode_update(post_connect_mode) else {
        return Ok(());
    };
    let updated = unsafe { SetNamedPipeHandleState(pipe_handle, &mode, null_mut(), null_mut()) };
    if updated == 0 {
        return Err(format!(
            "SetNamedPipeHandleState failed for connected audio frame pipe: {}",
            unsafe { GetLastError() }
        ));
    }
    Ok(())
}

#[cfg(windows)]
fn frame_pipe_wait_mode_update(post_connect_mode: FramePipePostConnectMode) -> Option<u32> {
    match post_connect_mode {
        FramePipePostConnectMode::PreserveNonBlocking => None,
        FramePipePostConnectMode::SwitchToBlocking => Some(PIPE_WAIT),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum PipeWriteAttemptError {
    Retry,
    Fatal(String),
}

fn write_all_with_bounded_retry<Attempt, Wait>(
    bytes: &[u8],
    deadline: Instant,
    mut attempt: Attempt,
    mut wait: Wait,
) -> Result<u32, String>
where
    Attempt: FnMut(&[u8]) -> Result<usize, PipeWriteAttemptError>,
    Wait: FnMut(),
{
    let mut offset = 0usize;
    while offset < bytes.len() {
        if Instant::now() >= deadline {
            return Err("audioFramePipeWriteTimeout".to_string());
        }
        match attempt(&bytes[offset..]) {
            Ok(0) | Err(PipeWriteAttemptError::Retry) => {
                wait();
            }
            Ok(written) => {
                if written > bytes.len() - offset {
                    return Err("audioFramePipeWriteReportedInvalidLength".to_string());
                }
                offset += written;
            }
            Err(PipeWriteAttemptError::Fatal(error)) => return Err(error),
        }
    }
    u32::try_from(offset).map_err(|_| "audioFramePipeWriteLengthOverflow".to_string())
}

#[cfg(windows)]
fn write_all_to_pipe_until(
    pipe_handle: HANDLE,
    bytes: &[u8],
    deadline: Instant,
) -> Result<u32, String> {
    write_all_with_bounded_retry(
        bytes,
        deadline,
        |remaining| {
            let chunk_len = remaining.len().min(u32::MAX as usize) as u32;
            let mut written = 0u32;
            let ok = unsafe {
                WriteFile(
                    pipe_handle,
                    remaining.as_ptr(),
                    chunk_len,
                    &mut written,
                    null_mut(),
                )
            };
            if ok != 0 {
                return Ok(written as usize);
            }
            let error = unsafe { GetLastError() };
            if error == ERROR_NO_DATA || error == ERROR_PIPE_LISTENING || error == ERROR_PIPE_BUSY {
                return Err(PipeWriteAttemptError::Retry);
            }
            Err(PipeWriteAttemptError::Fatal(format!(
                "WriteFile failed for audio frame pipe: {error}"
            )))
        },
        || thread::sleep(Duration::from_millis(1)),
    )
}

#[cfg(windows)]
fn write_all_to_pipe(pipe_handle: HANDLE, bytes: &[u8]) -> Result<u32, String> {
    write_all_to_pipe_until(
        pipe_handle,
        bytes,
        Instant::now() + FRAME_PIPE_WRITE_TIMEOUT,
    )
}

#[cfg(windows)]
fn wide_null(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(std::iter::once(0)).collect()
}

fn self_test_payload() -> Value {
    let enhancement = (|| -> Result<(), String> {
        let mut processor = MeetingEnhancer::new()?;
        processor.push(&[0; MEETING_OUTPUT_SAMPLES], &[0; MEETING_OUTPUT_SAMPLES])?;
        processor.finish()?;
        let mut output = Vec::with_capacity(MEETING_OUTPUT_SAMPLES);
        if !processor.pop(&mut output) || output.len() != MEETING_OUTPUT_SAMPLES {
            return Err("LocalVQE self-test did not produce a complete frame".into());
        }
        Ok(())
    })();
    json!({
        "sidecar": SIDECAR_NAME,
        "ok": enhancement.is_ok(),
        "meetingEnhancementVerified": enhancement.is_ok(),
        "error": enhancement.err(),
        "workerVersion": env!("CARGO_PKG_VERSION"),
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "capabilities": capabilities_payload(),
    })
}

fn capabilities_payload() -> Value {
    json!({
        "sidecar": SIDECAR_NAME,
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "commands": [
            "ping",
            "capabilities",
            "captureStart",
            "captureStatus",
            "captureStop",
            "meetingCaptureStart",
            "meetingCaptureStatus",
            "meetingCaptureStop",
            "prewarmStart",
            "prewarmStatus",
            "prewarmStop",
            "shutdown"
        ],
        "captureAvailable": wasapi_capture_enabled() || synthetic_capture_enabled(),
        "captureUnavailableReason": if wasapi_capture_enabled() || synthetic_capture_enabled() {
            Value::Null
        } else {
            Value::String("rustAudioCaptureDisabled".to_string())
        },
        "wasapiCaptureAvailable": wasapi_capture_enabled(),
        "wasapiLoopbackAvailable": wasapi_capture_enabled(),
        "meetingCaptureAvailable": wasapi_capture_enabled() || synthetic_capture_enabled(),
        "meetingEnhancement": {
            "available": scriber_localvqe::cpu_supported(),
            "implementation": "LocalVQE",
            "version": scriber_localvqe::MODEL_VERSION,
            "modelSha256": scriber_localvqe::MODEL_SHA256,
            "sampleRate": 16000,
            "hopSamples": 256,
            "echoCancellation": true,
            "noiseSuppression": true,
            "dereverberation": true,
            "modelEmbedded": true
        },
        "wasapiCaptureEnv": WASAPI_CAPTURE_ENV,
        "syntheticFramePipeAvailable": synthetic_capture_enabled(),
        "syntheticFramePipeEnv": SYNTHETIC_CAPTURE_ENV,
        "syntheticSignalAvailable": synthetic_signal_enabled(),
        "syntheticSignalEnv": SYNTHETIC_SIGNAL_ENV,
        "prewarmAvailable": wasapi_capture_enabled() || synthetic_capture_enabled(),
        "prewarmUnavailableReason": if wasapi_capture_enabled() || synthetic_capture_enabled() {
            Value::Null
        } else {
            Value::String("rustAudioPrewarmDisabled".to_string())
        },
        "syntheticPrewarmAvailable": synthetic_capture_enabled(),
        "wasapiPrewarmAvailable": wasapi_capture_enabled(),
        "audioFrameProtocol": audio_frame_protocol_payload(),
        "audioPreparation": codec_attestation_payload(),
    })
}

fn audio_frame_protocol_payload() -> Value {
    json!({
        "magic": "SAF1",
        "version": AUDIO_FRAME_VERSION,
        "headerBytes": AUDIO_FRAME_HEADER_LEN,
        "sampleFormat": "pcm_i16_le",
        "zeroLengthEndOfStream": true,
    })
}

fn response_payload(
    request_id: &str,
    success: bool,
    error_code: &str,
    fallback_reason: &str,
    started: Instant,
    payload: Value,
) -> Value {
    json!({
        "protocolVersion": SIDECAR_PROTOCOL_VERSION,
        "requestId": request_id,
        "success": success,
        "errorCode": if error_code.is_empty() { Value::Null } else { Value::String(error_code.to_string()) },
        "fallbackReason": if fallback_reason.is_empty() { Value::Null } else { Value::String(fallback_reason.to_string()) },
        "timingsMs": {
            "total": started.elapsed().as_secs_f64() * 1000.0,
        },
        "payload": payload,
    })
}

fn optional_u64(payload: &Value, key: &str, default: u64, max: u64) -> u64 {
    payload
        .as_object()
        .and_then(|object| object.get(key))
        .and_then(Value::as_u64)
        .unwrap_or(default)
        .min(max)
}

fn strict_optional_bool(payload: &Value, key: &str) -> Option<bool> {
    match payload.as_object().and_then(|object| object.get(key)) {
        None => Some(false),
        Some(Value::Bool(value)) => Some(*value),
        Some(_) => None,
    }
}

fn bounded_string(payload: &Value, key: &str, default: &str, max_chars: usize) -> String {
    let value = payload
        .as_object()
        .and_then(|object| object.get(key))
        .and_then(Value::as_str)
        .unwrap_or(default)
        .trim()
        .chars()
        .take(max_chars)
        .collect::<String>();
    if value.is_empty() {
        default.to_string()
    } else {
        value
    }
}
