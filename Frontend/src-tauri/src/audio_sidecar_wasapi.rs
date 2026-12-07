#[cfg(not(windows))]
fn start_wasapi_prewarm_impl(_request: CaptureRequest) -> Result<(PrewarmSession, Value), String> {
    Err("WASAPI prewarm is only implemented on Windows".to_string())
}

fn run_synthetic_prewarm_worker(
    request: CaptureRequest,
    control_rx: mpsc::Receiver<PrewarmWorkerCommand>,
    buffer: Arc<Mutex<PrewarmBuffer>>,
    ready_tx: Sender<Result<(), String>>,
) -> PrewarmStats {
    let mut stats = PrewarmStats::default();
    let mut ready_tx = Some(ready_tx);
    let frame_interval = Duration::from_secs_f64(
        (request.block_size as f64 / f64::from(request.sample_rate)).max(0.001),
    );
    let payload_len = usize::from(request.channels) * request.block_size as usize * 2;
    loop {
        match control_rx.recv_timeout(frame_interval) {
            Ok(PrewarmWorkerCommand::Stop) | Err(mpsc::RecvTimeoutError::Disconnected) => break,
            Ok(PrewarmWorkerCommand::Promote(promotion)) => {
                let _ = promotion.accepted_tx.send(Err(PrewarmPromotionFailure::new(
                    "prewarmPromotionRequiresWasapiWorker",
                    PrewarmPromotionFallback::AdoptWithOverlap,
                )));
                continue;
            }
            Ok(PrewarmWorkerCommand::DemoteToPrewarm(reply_tx)) => {
                let _ = reply_tx.send(CaptureWriterStats {
                    error: Some("prewarmDemoteRequiresWasapiWorker".to_string()),
                    ..CaptureWriterStats::default()
                });
                continue;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }
        let payload = vec![0_u8; payload_len];
        stats.total_blocks_observed = stats.total_blocks_observed.saturating_add(1);
        stats.total_audio_frames_observed = stats
            .total_audio_frames_observed
            .saturating_add(u64::from(request.block_size));
        match buffer.lock() {
            Ok(mut buffer) => {
                if let Err(error) = buffer.push(payload) {
                    let error = error.to_string();
                    if let Some(ready_tx) = ready_tx.take() {
                        let _ = ready_tx.send(Err(error.clone()));
                    }
                    stats.error = Some(error);
                    break;
                }
                stats.buffered_blocks = buffer.block_count();
                stats.buffered_audio_frames = buffer.audio_frame_count(request.block_size);
                stats.buffered_payload_bytes = buffer.payload_bytes();
            }
            Err(_) => {
                let error = "prewarmBufferLockPoisoned".to_string();
                if let Some(ready_tx) = ready_tx.take() {
                    let _ = ready_tx.send(Err(error.clone()));
                }
                stats.error = Some(error);
                break;
            }
        }
        if let Some(ready_tx) = ready_tx.take() {
            let _ = ready_tx.send(Ok(()));
        }
    }
    stats
}

#[cfg(windows)]
fn create_frame_pipe(pipe_path: &str) -> Result<HANDLE, String> {
    create_frame_pipe_with_wait_mode(pipe_path, PIPE_NOWAIT)
}

#[cfg(windows)]
fn create_meeting_output_pipe(pipe_path: &str) -> Result<HANDLE, String> {
    // ConnectNamedPipe cannot be bounded on a synchronous PIPE_WAIT instance. Create every
    // server end nonblocking, poll it with a deadline, then switch the connected instance back
    // to PIPE_WAIT before writing. Python still consumes an ordinary blocking byte stream.
    create_frame_pipe_with_wait_mode(pipe_path, PIPE_NOWAIT)
}

#[cfg(windows)]
fn create_frame_pipe_with_wait_mode(pipe_path: &str, wait_mode: u32) -> Result<HANDLE, String> {
    let wide = wide_null(pipe_path);
    let handle = unsafe {
        CreateNamedPipeW(
            wide.as_ptr(),
            PIPE_ACCESS_OUTBOUND,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | wait_mode,
            1,
            64 * 1024,
            0,
            0,
            null(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return Err(format!(
            "CreateNamedPipeW failed for audio frame pipe: {}",
            unsafe { GetLastError() }
        ));
    }
    Ok(handle)
}

#[cfg(windows)]
fn open_frame_pipe_reader(pipe_path: &str) -> Result<HANDLE, String> {
    let wide = wide_null(pipe_path);
    let handle = unsafe {
        CreateFileW(
            wide.as_ptr(),
            GENERIC_READ,
            0,
            null(),
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return Err(format!(
            "CreateFileW failed for upstream meeting frame pipe: {}",
            unsafe { GetLastError() }
        ));
    }
    Ok(handle)
}

#[cfg(windows)]
fn read_exact_from_pipe(
    handle: HANDLE,
    size: usize,
    stop_rx: &mpsc::Receiver<()>,
) -> Result<Vec<u8>, String> {
    let mut bytes = vec![0u8; size];
    let mut offset = 0usize;
    while offset < size {
        match stop_rx.try_recv() {
            Ok(()) | Err(TryRecvError::Disconnected) => {
                return Err("meetingRelayStopped".to_string())
            }
            Err(TryRecvError::Empty) => {}
        }
        let mut read = 0u32;
        let ok = unsafe {
            ReadFile(
                handle,
                bytes[offset..].as_mut_ptr(),
                (size - offset).min(u32::MAX as usize) as u32,
                &mut read,
                null_mut(),
            )
        };
        if ok == 0 {
            let error = unsafe { GetLastError() };
            if error == ERROR_NO_DATA {
                thread::sleep(Duration::from_millis(2));
                continue;
            }
            return Err(format!("meeting upstream ReadFile failed: {error}"));
        }
        if read == 0 {
            thread::sleep(Duration::from_millis(2));
            continue;
        }
        offset += read as usize;
    }
    Ok(bytes)
}

#[cfg(windows)]
fn read_meeting_frame(
    handle: HANDLE,
    stop_rx: &mpsc::Receiver<()>,
) -> Result<(AudioFrameHeader, Vec<u8>), String> {
    let header_bytes = read_exact_from_pipe(handle, AUDIO_FRAME_HEADER_LEN, stop_rx)?;
    let header = AudioFrameHeader::decode(&header_bytes)
        .map_err(|error| format!("meeting upstream frame header invalid: {error}"))?;
    let payload = read_exact_from_pipe(handle, header.payload_len as usize, stop_rx)?;
    Ok((header, payload))
}

#[cfg(windows)]
fn pcm_i16_into(payload: &[u8], samples: &mut Vec<i16>) -> Result<(), String> {
    if !payload.len().is_multiple_of(2) {
        return Err("meeting PCM payload has an odd byte length".to_string());
    }
    samples.clear();
    samples.extend(
        payload
            .chunks_exact(2)
            .map(|chunk| i16::from_le_bytes([chunk[0], chunk[1]])),
    );
    Ok(())
}

fn meeting_frame_energy(samples: &[i16]) -> f64 {
    samples
        .iter()
        .map(|sample| f64::from(*sample).powi(2))
        .sum::<f64>()
}

fn meeting_render_active_energy_threshold() -> f64 {
    64.0_f64.powi(2) * MEETING_OUTPUT_SAMPLES as f64
}

#[cfg(windows)]
fn downsample_meeting_48k_to_16k_into(
    samples: &[i16],
    output: &mut Vec<i16>,
) -> Result<(), String> {
    if samples.len() != MEETING_AEC_FRAME_SAMPLES || !samples.len().is_multiple_of(3) {
        return Err("meeting downsampler requires one 48 kHz 10ms frame".to_string());
    }
    output.clear();
    output.extend(samples.chunks_exact(3).map(|group| {
        let sum = i32::from(group[0]) + i32::from(group[1]) + i32::from(group[2]);
        (sum / 3).clamp(i32::from(i16::MIN), i32::from(i16::MAX)) as i16
    }));
    Ok(())
}

#[cfg(windows)]
fn pcm_bytes_into(samples: &[i16], payload: &mut Vec<u8>) {
    payload.clear();
    payload.extend(samples.iter().flat_map(|sample| sample.to_le_bytes()));
}

#[cfg(windows)]
fn write_meeting_frame(
    handle: HANDLE,
    header: AudioFrameHeader,
    payload: &[u8],
) -> Result<u64, String> {
    let encoded = header.encode().map_err(|error| error.to_string())?;
    let header_bytes = write_all_to_pipe(handle, &encoded)?;
    let payload_bytes = write_all_to_pipe(handle, payload)?;
    Ok(u64::from(header_bytes) + u64::from(payload_bytes))
}

const MEETING_ALIGNMENT_TOLERANCE_MICROS: u64 = 5_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum MeetingAlignmentAction {
    Pair,
    MicrophoneOnly,
    SystemOnly,
}

fn meeting_alignment_action(
    microphone_timestamp: Option<u64>,
    system_timestamp: Option<u64>,
) -> Option<MeetingAlignmentAction> {
    match (microphone_timestamp, system_timestamp) {
        (Some(microphone), Some(system))
            if microphone.abs_diff(system) <= MEETING_ALIGNMENT_TOLERANCE_MICROS =>
        {
            Some(MeetingAlignmentAction::Pair)
        }
        (Some(microphone), Some(system)) if microphone < system => {
            Some(MeetingAlignmentAction::MicrophoneOnly)
        }
        (Some(_), Some(_)) => Some(MeetingAlignmentAction::SystemOnly),
        (Some(_), None) => Some(MeetingAlignmentAction::MicrophoneOnly),
        (None, Some(_)) => Some(MeetingAlignmentAction::SystemOnly),
        (None, None) => None,
    }
}

#[cfg(windows)]
struct PendingMeetingFrame {
    header: AudioFrameHeader,
    microphone: [i16; MEETING_OUTPUT_SAMPLES],
    system: [i16; MEETING_OUTPUT_SAMPLES],
}

#[cfg(windows)]
fn emit_meeting_frame(
    outputs: &[HANDLE],
    frame: PendingMeetingFrame,
    clean: &[i16],
    enhanced: bool,
    stats: &mut MeetingRelayStats,
    payload: &mut Vec<u8>,
) -> Result<(), String> {
    let energy = meeting_frame_energy(&frame.system);
    if enhanced && energy >= meeting_render_active_energy_threshold() {
        stats.aec_render_active_frames = stats.aec_render_active_frames.saturating_add(1);
        stats.aec_render_energy += energy;
        stats.aec_raw_mic_energy += meeting_frame_energy(&frame.microphone);
        stats.aec_clean_mic_energy += meeting_frame_energy(clean);
    }
    for (handle, samples) in
        outputs
            .iter()
            .zip([frame.microphone.as_slice(), frame.system.as_slice(), clean])
    {
        pcm_bytes_into(samples, payload);
        stats.bytes_forwarded += write_meeting_frame(*handle, frame.header, payload)?;
    }
    stats.frames_processed += 1;
    Ok(())
}

#[cfg(windows)]
fn drain_meeting_enhancement(
    processor: &mut MeetingEnhancer,
    pending: &mut VecDeque<PendingMeetingFrame>,
    outputs: &[HANDLE],
    stats: &mut MeetingRelayStats,
    clean: &mut Vec<i16>,
    payload: &mut Vec<u8>,
) -> Result<(), String> {
    while processor.pop(clean) {
        let frame = pending
            .pop_front()
            .ok_or("LocalVQE output exceeded capture timeline")?;
        emit_meeting_frame(outputs, frame, clean, true, stats, payload)?;
    }
    Ok(())
}

#[cfg(windows)]
fn run_meeting_aec_relay(
    microphone_pipe: String,
    system_pipe: String,
    output_handles: Vec<isize>,
    stop_rx: mpsc::Receiver<()>,
    _delay_ms: i32,
    aec_enabled: bool,
    #[cfg(test)] test_burst: Option<Arc<tests::MeetingPipeFixture>>,
) -> MeetingRelayStats {
    let mut stats = MeetingRelayStats::default();
    let outputs: Vec<HANDLE> = output_handles
        .iter()
        .map(|handle| *handle as HANDLE)
        .collect();
    let result = (|| -> Result<(), String> {
        // Connecting upstream pipes starts bounded capture writes. Prepare the
        // model and all consumers first so a cold model cannot fill those pipes.
        let mut aec = if aec_enabled {
            // Force the real pipe regression beyond its buffer/write deadline
            // in tests; production performs no artificial wait.
            #[cfg(test)]
            thread::sleep(Duration::from_millis(1500));
            Some(MeetingEnhancer::new()?)
        } else {
            None
        };
        for handle in &outputs {
            wait_for_meeting_output_pipe_client(*handle, &stop_rx)?;
        }
        #[cfg(test)]
        if let Some(fixture) = &test_burst {
            fixture.relay_ready.store(true, Ordering::Release);
        }
        let microphone = open_frame_pipe_reader(&microphone_pipe)?;
        let system = match open_frame_pipe_reader(&system_pipe) {
            Ok(handle) => handle,
            Err(error) => {
                unsafe {
                    CloseHandle(microphone);
                }
                return Err(error);
            }
        };
        let processing = (|| -> Result<(), String> {
            let mut relay_sequence = 0u64;
            let mut microphone_frame = Some(read_meeting_frame(microphone, &stop_rx)?);
            let mut system_frame = Some(read_meeting_frame(system, &stop_rx)?);
            let mut microphone_done = false;
            let mut system_done = false;
            let mut mic_samples = Vec::with_capacity(MEETING_AEC_FRAME_SAMPLES);
            let mut system_samples = Vec::with_capacity(MEETING_AEC_FRAME_SAMPLES);
            let output_samples = MEETING_AEC_FRAME_SAMPLES / 3;
            let mut microphone_16k = Vec::with_capacity(output_samples);
            let mut system_16k = Vec::with_capacity(output_samples);
            let mut clean_16k = Vec::with_capacity(output_samples);
            let mut payload = Vec::with_capacity(output_samples * 2);
            let mut pending = VecDeque::with_capacity(4);
            let mut relay_terminal_timestamp_micros = 0_u64;
            let relay_result = (|| -> Result<(), String> {
                loop {
                    if microphone_frame.as_ref().is_some_and(|(header, payload)| {
                        header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0
                            && header.frame_count == 0
                            && payload.is_empty()
                    }) {
                        relay_terminal_timestamp_micros = relay_terminal_timestamp_micros.max(
                            microphone_frame
                                .as_ref()
                                .map(|(header, _)| header.timestamp_micros)
                                .unwrap_or_default(),
                        );
                        microphone_done = true;
                        microphone_frame = None;
                    }
                    if system_frame.as_ref().is_some_and(|(header, payload)| {
                        header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0
                            && header.frame_count == 0
                            && payload.is_empty()
                    }) {
                        relay_terminal_timestamp_micros = relay_terminal_timestamp_micros.max(
                            system_frame
                                .as_ref()
                                .map(|(header, _)| header.timestamp_micros)
                                .unwrap_or_default(),
                        );
                        system_done = true;
                        system_frame = None;
                    }
                    if microphone_done && system_done {
                        break;
                    }
                    let microphone_timestamp = microphone_frame
                        .as_ref()
                        .map(|(header, _)| header.timestamp_micros);
                    let system_timestamp = system_frame
                        .as_ref()
                        .map(|(header, _)| header.timestamp_micros);
                    let Some(action) =
                        meeting_alignment_action(microphone_timestamp, system_timestamp)
                    else {
                        break;
                    };
                    if let (Some(microphone), Some(system)) =
                        (microphone_timestamp, system_timestamp)
                    {
                        stats.max_input_skew_micros =
                            stats.max_input_skew_micros.max(microphone.abs_diff(system));
                    }
                    let consume_microphone = matches!(
                        action,
                        MeetingAlignmentAction::Pair | MeetingAlignmentAction::MicrophoneOnly
                    );
                    let consume_system = matches!(
                        action,
                        MeetingAlignmentAction::Pair | MeetingAlignmentAction::SystemOnly
                    );
                    let microphone_item = if consume_microphone {
                        microphone_frame.take()
                    } else {
                        stats.microphone_padding_frames =
                            stats.microphone_padding_frames.saturating_add(1);
                        None
                    };
                    let system_item = if consume_system {
                        system_frame.take()
                    } else {
                        stats.system_padding_frames = stats.system_padding_frames.saturating_add(1);
                        None
                    };
                    if let Some((_, payload)) = microphone_item.as_ref() {
                        pcm_i16_into(payload, &mut mic_samples)?;
                    } else {
                        mic_samples.clear();
                        mic_samples.resize(MEETING_AEC_FRAME_SAMPLES, 0);
                    }
                    if let Some((_, payload)) = system_item.as_ref() {
                        pcm_i16_into(payload, &mut system_samples)?;
                    } else {
                        system_samples.clear();
                        system_samples.resize(MEETING_AEC_FRAME_SAMPLES, 0);
                    }
                    if mic_samples.len() != MEETING_AEC_FRAME_SAMPLES
                        || system_samples.len() != MEETING_AEC_FRAME_SAMPLES
                    {
                        return Err("meeting LocalVQE received a non-10ms source frame".to_string());
                    }
                    downsample_meeting_48k_to_16k_into(&mic_samples, &mut microphone_16k)?;
                    downsample_meeting_48k_to_16k_into(&system_samples, &mut system_16k)?;
                    let timestamp_micros = match action {
                        MeetingAlignmentAction::Pair => microphone_timestamp
                            .unwrap_or_default()
                            .max(system_timestamp.unwrap_or_default()),
                        MeetingAlignmentAction::MicrophoneOnly => {
                            microphone_timestamp.unwrap_or_default()
                        }
                        MeetingAlignmentAction::SystemOnly => system_timestamp.unwrap_or_default(),
                    };
                    relay_terminal_timestamp_micros =
                        relay_terminal_timestamp_micros.max(timestamp_micros);
                    let microphone_eos = microphone_item.as_ref().is_some_and(|(header, _)| {
                        header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0
                    });
                    let system_eos = system_item.as_ref().is_some_and(|(header, _)| {
                        header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM != 0
                    });
                    let mut combined_flags = microphone_item
                        .as_ref()
                        .map(|(header, _)| header.flags)
                        .unwrap_or_default()
                        | system_item
                            .as_ref()
                            .map(|(header, _)| header.flags)
                            .unwrap_or_default();
                    combined_flags &= !AUDIO_FRAME_FLAG_END_OF_STREAM;
                    let common_header = AudioFrameHeader::new(
                        (MEETING_OUTPUT_SAMPLES * 2) as u32,
                        relay_sequence,
                        timestamp_micros,
                        160,
                        1,
                        combined_flags,
                    )
                    .map_err(|error| error.to_string())?;
                    let frame = PendingMeetingFrame {
                        header: common_header,
                        microphone: microphone_16k
                            .as_slice()
                            .try_into()
                            .map_err(|_| "invalid microphone frame")?,
                        system: system_16k
                            .as_slice()
                            .try_into()
                            .map_err(|_| "invalid system frame")?,
                    };
                    if let Some(processor) = aec.as_mut() {
                        if pending.len() >= 4 {
                            return Err("LocalVQE exceeded bounded timeline buffer".into());
                        }
                        processor.push(&system_16k, &microphone_16k)?;
                        pending.push_back(frame);
                        drain_meeting_enhancement(
                            processor,
                            &mut pending,
                            &outputs,
                            &mut stats,
                            &mut clean_16k,
                            &mut payload,
                        )?;
                    } else {
                        emit_meeting_frame(
                            &outputs,
                            frame,
                            &microphone_16k,
                            false,
                            &mut stats,
                            &mut payload,
                        )?;
                    }
                    relay_sequence = relay_sequence.saturating_add(1);
                    if consume_microphone {
                        if microphone_eos {
                            microphone_done = true;
                        } else {
                            microphone_frame = Some(read_meeting_frame(microphone, &stop_rx)?);
                        }
                    }
                    if consume_system {
                        if system_eos {
                            system_done = true;
                        } else {
                            system_frame = Some(read_meeting_frame(system, &stop_rx)?);
                        }
                    }
                }
                Ok(())
            })();
            if let Err(error) = relay_result {
                if error != "meetingRelayStopped" {
                    return Err(error);
                }
            }
            // Explicit Stop/Pause interrupts the source read before source EOF.
            // Flush accepted audio on that path too, before closing any output.
            if let Some(processor) = aec.as_mut() {
                processor.finish()?;
                drain_meeting_enhancement(
                    processor,
                    &mut pending,
                    &outputs,
                    &mut stats,
                    &mut clean_16k,
                    &mut payload,
                )?;
            }
            if !pending.is_empty() {
                return Err("LocalVQE did not flush the complete capture timeline".into());
            }
            let terminal = AudioFrameHeader::new(
                0,
                relay_sequence,
                relay_terminal_timestamp_micros,
                0,
                1,
                AUDIO_FRAME_FLAG_END_OF_STREAM,
            )
            .map_err(|error| error.to_string())?;
            for handle in &outputs {
                stats.bytes_forwarded += write_meeting_frame(*handle, terminal, &[])?;
            }
            Ok(())
        })();
        unsafe {
            CloseHandle(microphone);
            CloseHandle(system);
        }
        processing
    })();
    if let Err(error) = result {
        if error != "meetingRelayStopped" {
            stats.error = Some(error);
        }
    }
    for handle in outputs {
        unsafe {
            FlushFileBuffers(handle);
            DisconnectNamedPipe(handle);
            CloseHandle(handle);
        }
    }
    stats
}

#[cfg(windows)]
fn run_synthetic_frame_pipe_writer(
    pipe_handle: HANDLE,
    #[cfg(test)] test_burst: Option<Arc<tests::MeetingPipeFixture>>,
    request: CaptureRequest,
    stop_rx: mpsc::Receiver<()>,
    mut adopted_prebuffer_blocks: Vec<Vec<u8>>,
    synthetic_pcm_fixture: Option<Vec<u8>>,
    exact_fixture_live_blocks: Option<u64>,
) -> CaptureWriterStats {
    let mut stats = CaptureWriterStats::default();
    stats.start_audio_preparation(&request);
    let started = request.clock_origin.unwrap_or_else(Instant::now);
    let connect_result = wait_for_pipe_client(pipe_handle, &stop_rx);
    if let Err(err) = connect_result {
        stats.error = Some(err);
        unsafe {
            CloseHandle(pipe_handle);
        }
        return stats;
    }
    stats.connected = true;
    #[cfg(test)]
    if test_burst
        .as_ref()
        .is_some_and(|fixture| !fixture.relay_ready.load(Ordering::Acquire))
    {
        stats.error = Some(
            "Meeting source connected before enhancement and output readers were ready".into(),
        );
        unsafe { CloseHandle(pipe_handle) };
        return stats;
    }

    let mut sequence = 0_u64;
    let adopted_prebuffer_count = adopted_prebuffer_blocks.len() as u64;
    let has_adopted_prebuffer = adopted_prebuffer_count > 0;
    if let Err(err) = write_adopted_prebuffer_blocks(
        pipe_handle,
        &request,
        &mut adopted_prebuffer_blocks,
        started,
        &mut sequence,
        &mut stats,
    ) {
        stats.error = Some(err);
        stats.finish_audio_preparation(false);
        unsafe {
            DisconnectNamedPipe(pipe_handle);
            CloseHandle(pipe_handle);
        }
        return stats;
    }

    let frame_interval = Duration::from_secs_f64(
        (request.block_size as f64 / f64::from(request.sample_rate)).max(0.001),
    );
    let prebuffer_frame_target = if !has_adopted_prebuffer {
        requested_prebuffer_frame_count(&request)
    } else {
        0
    };
    let mut prebuffer_frames_written = 0_u32;
    let mut exact_fixture_blocks_written = 0_u64;
    #[cfg(test)]
    let mut burst_ended = false;
    let mut exact_fixture_interrupted = false;
    let stream_started_micros = started.elapsed().as_micros().min(u128::from(u64::MAX)) as u64;
    loop {
        match stop_rx.try_recv() {
            Ok(()) | Err(TryRecvError::Disconnected) => {
                if exact_fixture_live_blocks
                    .is_some_and(|block_count| exact_fixture_blocks_written < block_count)
                {
                    exact_fixture_interrupted = true;
                    stats.error = Some(PROVIDER_REPLAY_FIXTURE_EXACT_END_INTERRUPTED.to_string());
                }
                break;
            }
            Err(TryRecvError::Empty) => {}
        }

        let flags = if prebuffer_frames_written < prebuffer_frame_target {
            prebuffer_frames_written = prebuffer_frames_written.saturating_add(1);
            AUDIO_FRAME_FLAG_PREBUFFER
        } else {
            0
        };
        let payload_sequence = sequence.saturating_sub(adopted_prebuffer_count);
        let payload =
            synthetic_frame_payload(&request, payload_sequence, synthetic_pcm_fixture.as_deref());
        if let Err(error) = write_wasapi_capture_frame(
            pipe_handle,
            &request,
            payload,
            flags,
            stream_started_micros,
            &mut sequence,
            &mut stats,
        ) {
            stats.error = Some(error);
            break;
        }
        exact_fixture_blocks_written = exact_fixture_blocks_written.saturating_add(1);
        #[cfg(test)]
        if test_burst.is_some() && exact_fixture_blocks_written == tests::MEETING_BURST_FRAMES {
            burst_ended = true;
            break;
        }
        if exact_fixture_live_blocks
            .is_some_and(|block_count| exact_fixture_blocks_written >= block_count)
        {
            break;
        }
        thread::sleep(frame_interval);
    }

    // An interrupted exact replay is a failed capture, but the connected
    // reader still needs one terminal frame so it can drain and close without
    // mistaking cleanup for a truncated named pipe. Preserve the interruption
    // error after writing EOS so neither the capture nor a preparation artifact
    // can be reported as successful.
    if stats.error.is_none() || exact_fixture_interrupted {
        stats.capture_stopped_timestamp_ns = query_performance_timestamp_ns();
        let timestamp_micros = started.elapsed().as_micros().min(u128::from(u64::MAX)) as u64;
        if let Err(error) = write_capture_end_of_stream(
            pipe_handle,
            &request,
            timestamp_micros,
            &mut sequence,
            &mut stats,
        ) {
            stats.error = Some(if exact_fixture_interrupted {
                format!("{PROVIDER_REPLAY_FIXTURE_EXACT_END_INTERRUPTED}: {error}")
            } else {
                error
            });
        }
    }
    let capture_succeeded = stats.error.is_none() && stats.eos_written;
    stats.finish_audio_preparation(capture_succeeded);
    // DisconnectNamedPipe discards unread bytes. Keep the finite test input
    // (including EOS) readable until the real Meeting stop releases the relay.
    #[cfg(test)]
    if burst_ended && stats.eos_written {
        let _ = stop_rx.recv();
    }
    unsafe {
        DisconnectNamedPipe(pipe_handle);
        CloseHandle(pipe_handle);
    }
    stats
}

#[cfg(windows)]
fn write_adopted_prebuffer_blocks(
    pipe_handle: HANDLE,
    request: &CaptureRequest,
    blocks: &mut Vec<Vec<u8>>,
    started: Instant,
    sequence: &mut u64,
    stats: &mut CaptureWriterStats,
) -> Result<(), String> {
    let write_deadline = Instant::now() + PREWARM_BURST_WRITE_TIMEOUT;
    for payload in blocks.drain(..) {
        let bytes_per_frame = usize::from(request.channels).saturating_mul(2);
        if bytes_per_frame == 0
            || payload.is_empty()
            || !payload.len().is_multiple_of(bytes_per_frame)
        {
            return Err("adopted prewarm PCM payload is not frame-aligned".to_string());
        }
        let frame_count: u32 = (payload.len() / bytes_per_frame)
            .try_into()
            .map_err(|_| "adopted prewarm frame count overflow".to_string())?;
        let timestamp_micros = started.elapsed().as_micros().min(u128::from(u64::MAX)) as u64;
        let header = AudioFrameHeader::new(
            payload.len() as u32,
            *sequence,
            timestamp_micros,
            frame_count,
            request.channels,
            AUDIO_FRAME_FLAG_PREBUFFER,
        )
        .map_err(|err| format!("adopted prewarm frame header failed: {err}"))?;
        let encoded_header = header
            .encode()
            .map_err(|err| format!("adopted prewarm frame encode failed: {err}"))?;
        // Move the capture-owned allocation into shared ownership. The frame
        // pipe and optional WAV preparation then borrow the same PCM bytes.
        let payload = Arc::new(payload);
        let header_bytes = write_all_to_pipe_until(pipe_handle, &encoded_header, write_deadline)?;
        let payload_bytes =
            write_all_to_pipe_until(pipe_handle, payload.as_slice(), write_deadline)?;
        let bytes_written = u64::from(header_bytes) + u64::from(payload_bytes);
        stats.frames_written = stats.frames_written.saturating_add(1);
        stats.prebuffer_frames_written = stats.prebuffer_frames_written.saturating_add(1);
        stats.bytes_written = stats.bytes_written.saturating_add(bytes_written);
        stats.last_frame_timestamp_micros = Some(timestamp_micros);
        stats.last_audio_frame_captured_timestamp_ns = query_performance_timestamp_ns();
        stats.submit_audio_preparation(payload);
        *sequence = (*sequence).saturating_add(1);
        stats.next_sequence = *sequence;
    }
    Ok(())
}

fn requested_prebuffer_frame_count(request: &CaptureRequest) -> u32 {
    if request.prebuffer_ms == 0 || request.block_size == 0 || request.sample_rate == 0 {
        return 0;
    }
    let requested_samples =
        u64::from(request.sample_rate).saturating_mul(u64::from(request.prebuffer_ms)) / 1000;
    if requested_samples == 0 {
        return 0;
    }
    let blocks = requested_samples.div_ceil(u64::from(request.block_size));
    blocks.min(u64::from(u32::MAX)) as u32
}

#[cfg(windows)]
// Capture handoff state is kept explicit because these values cross the
// prewarm/pipe/readiness ownership boundary and are audited independently.
#[allow(clippy::too_many_arguments)]
fn run_wasapi_capture_writer(
    pipe_handle: HANDLE,
    _pipe_path: String,
    request: CaptureRequest,
    stop_rx: mpsc::Receiver<()>,
    ready_tx: Sender<Result<WasapiReady, String>>,
    adopted_prebuffer_blocks: Vec<Vec<u8>>,
    adopted_native_endpoint_id_hash: Value,
    defer_ready_until_after_pipe: bool,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
    mut deferred_prewarm_session: Option<PrewarmSession>,
) -> CaptureWriterStats {
    let mut stats = CaptureWriterStats::default();
    let mut ready_sent = false;
    let started = request.clock_origin.unwrap_or_else(Instant::now);
    stats.start_audio_preparation(&request);
    let result = run_wasapi_capture_writer_inner(
        pipe_handle,
        &request,
        &stop_rx,
        &ready_tx,
        &mut ready_sent,
        &mut stats,
        started,
        adopted_prebuffer_blocks,
        &adopted_native_endpoint_id_hash,
        defer_ready_until_after_pipe,
        microphone_channel_selection,
        &mut deferred_prewarm_session,
    );
    if let Err(err) = result {
        if !ready_sent {
            let _ = ready_tx.send(Err(err.clone()));
        }
        stats.error = Some(err);
    }
    if let Some(stop_payload) = stop_deferred_prewarm_session(
        &mut deferred_prewarm_session,
        "captureWriterFinishedBeforePrewarmHandoff",
    ) {
        stats.deferred_prewarm_stop = Some(stop_payload);
    }
    if stats.error.is_none() && stats.connected {
        let mut sequence = stats.next_sequence;
        let timestamp_micros = started.elapsed().as_micros().min(u128::from(u64::MAX)) as u64;
        if let Err(error) = write_capture_end_of_stream(
            pipe_handle,
            &request,
            timestamp_micros,
            &mut sequence,
            &mut stats,
        ) {
            stats.error = Some(error);
        }
    }
    let capture_succeeded = stats.error.is_none() && stats.eos_written;
    stats.finish_audio_preparation(capture_succeeded);
    unsafe {
        DisconnectNamedPipe(pipe_handle);
        CloseHandle(pipe_handle);
    }
    stats
}

#[cfg(windows)]
fn run_wasapi_prewarm_worker(
    request: CaptureRequest,
    control_rx: mpsc::Receiver<PrewarmWorkerCommand>,
    wake_event: Option<Arc<Win32WakeEvent>>,
    ready_tx: Sender<Result<WasapiReady, String>>,
    buffer: Arc<Mutex<PrewarmBuffer>>,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
) -> PrewarmStats {
    let mut stats = PrewarmStats::default();
    let mut ready_sent = false;
    let result = run_wasapi_prewarm_worker_inner(
        &request,
        &control_rx,
        wake_event.as_deref(),
        &ready_tx,
        &mut ready_sent,
        &mut stats,
        buffer,
        microphone_channel_selection,
    );
    if let Err(err) = result {
        if !ready_sent {
            let _ = ready_tx.send(Err(err.clone()));
        }
        stats.error = Some(err);
    }
    stats
}

#[cfg(windows)]
struct WasapiSelectedDevice {
    device: IMMDevice,
    endpoint_id_hash: Value,
    endpoint_selection: Value,
}

#[cfg(windows)]
fn select_wasapi_capture_device(
    enumerator: &IMMDeviceEnumerator,
    request: &CaptureRequest,
) -> Result<WasapiSelectedDevice, String> {
    let loopback = request.capture_kind.eq_ignore_ascii_case("loopback");
    let data_flow = if loopback { eRender } else { eCapture };
    let requested_hash = request.native_endpoint_id_hash.trim();
    if !requested_hash.is_empty() {
        let collection =
            unsafe { enumerator.EnumAudioEndpoints(data_flow, DEVICE_STATE_ACTIVE) }
                .map_err(|err| format!("WASAPI capture endpoint enumeration failed: {err}"))?;
        let count = unsafe { collection.GetCount() }
            .map_err(|err| format!("WASAPI capture endpoint count failed: {err}"))?;
        for index in 0..count {
            let device = unsafe { collection.Item(index) }
                .map_err(|err| format!("WASAPI capture endpoint item {index} failed: {err}"))?;
            let endpoint_hash = unsafe { wasapi_endpoint_id_hash_string(&device) };
            if endpoint_hash.as_deref() == Some(requested_hash) {
                let endpoint_id_hash = Value::String(requested_hash.to_string());
                return Ok(WasapiSelectedDevice {
                    device,
                    endpoint_selection: endpoint_selection_payload(
                        request,
                        endpoint_id_hash.clone(),
                        "nativeEndpointHash",
                        false,
                        Value::Null,
                    ),
                    endpoint_id_hash,
                });
            }
        }
        return Err(format!(
            "requested native WASAPI capture endpoint hash was not found: {requested_hash}"
        ));
    }

    if !is_default_device_preference(&request.device_preference) {
        return Err(
            "requested non-default WASAPI capture has no native endpoint hash; refusing default fallback"
                .to_string(),
        );
    }

    let device = unsafe { enumerator.GetDefaultAudioEndpoint(data_flow, eConsole) }
        .map_err(|err| format!("default WASAPI endpoint unavailable: {err}"))?;
    let endpoint_id_hash = unsafe { wasapi_endpoint_id_hash(&device) };
    Ok(WasapiSelectedDevice {
        device,
        endpoint_selection: endpoint_selection_payload(
            request,
            endpoint_id_hash.clone(),
            "default",
            true,
            Value::Null,
        ),
        endpoint_id_hash,
    })
}

fn is_default_device_preference(value: &str) -> bool {
    let normalized = value.trim().to_ascii_lowercase();
    normalized.is_empty() || normalized == "default" || normalized == "none"
}

fn validate_prewarm_endpoint_continuity(
    prewarm_endpoint_id_hash: &Value,
    replacement_endpoint_id_hash: &Value,
) -> Result<(), String> {
    let prewarm_hash = prewarm_endpoint_id_hash
        .as_str()
        .map(str::trim)
        .filter(|value| !value.is_empty());
    let replacement_hash = replacement_endpoint_id_hash
        .as_str()
        .map(str::trim)
        .filter(|value| !value.is_empty());
    if let (Some(prewarm_hash), Some(replacement_hash)) = (prewarm_hash, replacement_hash) {
        if prewarm_hash != replacement_hash {
            // Do not put either endpoint hash in the error. The caller needs
            // only the fail-closed reason, and no prewarm block may be written
            // once this mismatch has been observed.
            return Err("prewarmEndpointChangedDuringHandoff".to_string());
        }
    }
    Ok(())
}

fn endpoint_selection_payload(
    request: &CaptureRequest,
    selected_endpoint_id_hash: Value,
    mode: &str,
    used_default_endpoint: bool,
    fallback_reason: Value,
) -> Value {
    json!({
        "mode": mode,
        "requestedDevicePreference": request.device_preference,
        "requestedPortAudioLabel": request.port_audio_label,
        "requestedNativeEndpointIdHash": if request.native_endpoint_id_hash.is_empty() {
            Value::Null
        } else {
            Value::String(request.native_endpoint_id_hash.clone())
        },
        "selectedNativeEndpointIdHash": selected_endpoint_id_hash,
        "usedDefaultEndpoint": used_default_endpoint,
        "fallbackReason": fallback_reason,
    })
}

#[cfg(windows)]
#[allow(clippy::too_many_arguments)]
fn run_wasapi_capture_writer_inner(
    pipe_handle: HANDLE,
    request: &CaptureRequest,
    stop_rx: &mpsc::Receiver<()>,
    ready_tx: &Sender<Result<WasapiReady, String>>,
    ready_sent: &mut bool,
    stats: &mut CaptureWriterStats,
    started: Instant,
    mut adopted_prebuffer_blocks: Vec<Vec<u8>>,
    adopted_native_endpoint_id_hash: &Value,
    defer_ready_until_after_pipe: bool,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
    deferred_prewarm_session: &mut Option<PrewarmSession>,
) -> Result<(), String> {
    let mut sequence = 0_u64;
    if defer_ready_until_after_pipe {
        wait_for_pipe_client(pipe_handle, stop_rx)?;
        stats.connected = true;
        match stop_rx.try_recv() {
            Ok(()) | Err(TryRecvError::Disconnected) => return Ok(()),
            Err(TryRecvError::Empty) => {}
        }
    }

    unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
        .ok()
        .map_err(|err| format!("COM initialization failed for WASAPI capture: {err}"))?;

    let result = (|| -> Result<(), String> {
        let enumerator: IMMDeviceEnumerator =
            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                .map_err(|err| format!("MMDeviceEnumerator creation failed: {err}"))?;
        let selected = select_wasapi_capture_device(&enumerator, request)?;
        let device = selected.device;
        let endpoint_id_hash = selected.endpoint_id_hash.clone();
        if defer_ready_until_after_pipe {
            validate_prewarm_endpoint_continuity(
                adopted_native_endpoint_id_hash,
                &endpoint_id_hash,
            )?;
        }
        let client: IAudioClient = unsafe { device.Activate(CLSCTX_ALL, None) }
            .map_err(|err| format!("IAudioClient activation failed: {err}"))?;
        let mix_format_ptr = unsafe { client.GetMixFormat() }
            .map_err(|err| format!("GetMixFormat failed: {err}"))?;
        let mix_format = unsafe { wasapi_mix_format_from_ptr(mix_format_ptr) };
        let initialize_args = wasapi_shared_initialize_args(&request.capture_kind);
        let init_result = unsafe {
            client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                initialize_args.stream_flags,
                initialize_args.buffer_duration_100ns,
                initialize_args.periodicity_100ns,
                mix_format_ptr,
                None,
            )
        };
        unsafe {
            CoTaskMemFree(Some(mix_format_ptr.cast::<c_void>()));
        }
        let mix_format = mix_format?;
        init_result.map_err(|err| format!("WASAPI shared-mode Initialize failed: {err}"))?;
        let capture_client: IAudioCaptureClient = unsafe { client.GetService() }
            .map_err(|err| format!("IAudioCaptureClient service unavailable: {err}"))?;

        if defer_ready_until_after_pipe {
            // Selection is now stable and its opened endpoint was verified
            // against the prewarm source. Only now may old-source audio become
            // visible to the consumer; a default-device A→B switch therefore
            // fails without emitting a mixed transcript prefix.
            write_adopted_prebuffer_blocks(
                pipe_handle,
                request,
                &mut adopted_prebuffer_blocks,
                started,
                &mut sequence,
                stats,
            )?;
            match stop_rx.try_recv() {
                Ok(()) | Err(TryRecvError::Disconnected) => return Ok(()),
                Err(TryRecvError::Empty) => {}
            }
        }

        unsafe { client.Start() }.map_err(|err| format!("WASAPI Start failed: {err}"))?;
        let stream_started_micros = started.elapsed().as_micros().min(u128::from(u64::MAX)) as u64;
        let mut native_stopped = false;
        let capture_result = (|| -> Result<(), String> {
            if defer_ready_until_after_pipe {
                if let Some((stop_payload, tail_blocks)) =
                    finish_deferred_prewarm_handoff(deferred_prewarm_session, "adoptedIntoCapture")
                {
                    stats.deferred_prewarm_stop = Some(stop_payload);
                    let mut tail_blocks = tail_blocks?;
                    // The initial rolling window was written before the
                    // replacement client started. Append every block produced
                    // after that snapshot exactly once, still marked as
                    // prebuffer, before consuming replacement-client frames.
                    write_adopted_prebuffer_blocks(
                        pipe_handle,
                        request,
                        &mut tail_blocks,
                        started,
                        &mut sequence,
                        stats,
                    )?;
                }
            }
            let ready = Ok(WasapiReady {
                endpoint_id_hash,
                endpoint_selection: selected.endpoint_selection,
                mix_format: mix_format.clone(),
            });
            if defer_ready_until_after_pipe {
                let _ = ready_tx.send(ready);
            } else {
                ready_tx
                    .send(ready)
                    .map_err(|err| format!("could not report WASAPI readiness: {err}"))?;
            }
            *ready_sent = true;

            if !defer_ready_until_after_pipe {
                wait_for_pipe_client(pipe_handle, stop_rx)?;
                stats.connected = true;
                write_adopted_prebuffer_blocks(
                    pipe_handle,
                    request,
                    &mut adopted_prebuffer_blocks,
                    started,
                    &mut sequence,
                    stats,
                )?;
            }
            pump_wasapi_capture(
                pipe_handle,
                request,
                stop_rx,
                &client,
                &capture_client,
                mix_format,
                stats,
                stream_started_micros,
                sequence,
                !defer_ready_until_after_pipe,
                microphone_channel_selection,
                &mut native_stopped,
            )
        })();
        if capture_result.is_ok() && native_stopped {
            // The pump returns only after Stop and the final queued WASAPI
            // packets/converter tail have been drained.
            stats.capture_stopped_timestamp_ns = query_performance_timestamp_ns();
        }
        if !native_stopped {
            let stop_result = unsafe { client.Stop() };
            if let Err(err) = stop_result {
                if capture_result.is_ok() {
                    return Err(format!("WASAPI Stop failed: {err}"));
                }
            }
        }
        capture_result
    })();

    unsafe {
        CoUninitialize();
    }
    result
}

#[cfg(windows)]
#[allow(clippy::too_many_arguments)]
fn run_wasapi_prewarm_worker_inner(
    request: &CaptureRequest,
    control_rx: &mpsc::Receiver<PrewarmWorkerCommand>,
    wake_event: Option<&Win32WakeEvent>,
    ready_tx: &Sender<Result<WasapiReady, String>>,
    ready_sent: &mut bool,
    stats: &mut PrewarmStats,
    buffer: Arc<Mutex<PrewarmBuffer>>,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
) -> Result<(), String> {
    unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
        .ok()
        .map_err(|err| format!("COM initialization failed for WASAPI prewarm: {err}"))?;

    let result = (|| -> Result<(), String> {
        let enumerator: IMMDeviceEnumerator =
            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                .map_err(|err| format!("MMDeviceEnumerator creation failed: {err}"))?;
        let selected = select_wasapi_capture_device(&enumerator, request)?;
        let device = selected.device;
        let endpoint_id_hash = selected.endpoint_id_hash.clone();
        let client: IAudioClient = unsafe { device.Activate(CLSCTX_ALL, None) }
            .map_err(|err| format!("IAudioClient activation failed: {err}"))?;
        let mix_format_ptr = unsafe { client.GetMixFormat() }
            .map_err(|err| format!("GetMixFormat failed: {err}"))?;
        let mix_format = unsafe { wasapi_mix_format_from_ptr(mix_format_ptr) };
        let initialize_args = wasapi_shared_initialize_args("microphone");
        // Request a 1.0 s shared-mode WASAPI kernel buffer for prewarm so idle
        // capture can wake at ~4 Hz without ever overflowing the hardware ring.
        // Drivers that reject 1.0 s transparently fall back to the standard 100 ms buffer.
        const PREWARM_IDLE_BUFFER_DURATION_100NS: i64 = 10_000_000;
        let audio_event = Win32WakeEvent::new();
        let (init_result, event_driven_audio) = if let Some(ref ev) = audio_event {
            let res = unsafe {
                let large = client.Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    initialize_args.stream_flags | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                    PREWARM_IDLE_BUFFER_DURATION_100NS,
                    initialize_args.periodicity_100ns,
                    mix_format_ptr,
                    None,
                );
                if large.is_ok() {
                    large
                } else {
                    client.Initialize(
                        AUDCLNT_SHAREMODE_SHARED,
                        initialize_args.stream_flags | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                        initialize_args.buffer_duration_100ns,
                        initialize_args.periodicity_100ns,
                        mix_format_ptr,
                        None,
                    )
                }
            };
            if res.is_ok() {
                if unsafe { client.SetEventHandle(windows::Win32::Foundation::HANDLE(ev.raw())) }
                    .is_ok()
                {
                    (Ok(()), true)
                } else {
                    (Ok(()), false)
                }
            } else {
                // Fallback for drivers rejecting AUDCLNT_STREAMFLAGS_EVENTCALLBACK.
                let fallback = unsafe {
                    let large = client.Initialize(
                        AUDCLNT_SHAREMODE_SHARED,
                        initialize_args.stream_flags,
                        PREWARM_IDLE_BUFFER_DURATION_100NS,
                        initialize_args.periodicity_100ns,
                        mix_format_ptr,
                        None,
                    );
                    if large.is_ok() {
                        large
                    } else {
                        client.Initialize(
                            AUDCLNT_SHAREMODE_SHARED,
                            initialize_args.stream_flags,
                            initialize_args.buffer_duration_100ns,
                            initialize_args.periodicity_100ns,
                            mix_format_ptr,
                            None,
                        )
                    }
                };
                (fallback, false)
            }
        } else {
            let res = unsafe {
                let large = client.Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    initialize_args.stream_flags,
                    PREWARM_IDLE_BUFFER_DURATION_100NS,
                    initialize_args.periodicity_100ns,
                    mix_format_ptr,
                    None,
                );
                if large.is_ok() {
                    large
                } else {
                    client.Initialize(
                        AUDCLNT_SHAREMODE_SHARED,
                        initialize_args.stream_flags,
                        initialize_args.buffer_duration_100ns,
                        initialize_args.periodicity_100ns,
                        mix_format_ptr,
                        None,
                    )
                }
            };
            (res, false)
        };
        unsafe {
            CoTaskMemFree(Some(mix_format_ptr.cast::<c_void>()));
        }
        let mix_format = mix_format?;
        init_result.map_err(|err| format!("WASAPI shared-mode Initialize failed: {err}"))?;
        let actual_buffer_frames = unsafe { client.GetBufferSize() }.unwrap_or(0);
        let capture_client: IAudioCaptureClient = unsafe { client.GetService() }
            .map_err(|err| format!("IAudioCaptureClient service unavailable: {err}"))?;

        unsafe { client.Start() }.map_err(|err| format!("WASAPI Start failed: {err}"))?;
        let mut native_stopped = false;
        let prewarm_result = (|| -> Result<(), String> {
            // Readiness means the replacement IAudioClient is already running,
            // not merely initialized. The Tauri owner may stop the previous
            // Live Mic capture as soon as it receives this message, so sending
            // it before Start() creates a visible privacy-indicator gap.
            ready_tx
                .send(Ok(WasapiReady {
                    endpoint_id_hash: endpoint_id_hash.clone(),
                    endpoint_selection: selected.endpoint_selection,
                    mix_format: mix_format.clone(),
                }))
                .map_err(|err| format!("could not report WASAPI prewarm readiness: {err}"))?;
            *ready_sent = true;

            pump_wasapi_prewarm(WasapiPrewarmPumpContext {
                request,
                control_rx,
                audio_event: if event_driven_audio {
                    audio_event.as_ref()
                } else {
                    None
                },
                wake_event,
                prewarm_endpoint_id_hash: &endpoint_id_hash,
                audio_client: &client,
                capture_client: &capture_client,
                mix_format,
                actual_buffer_frames,
                stats,
                buffer,
                microphone_channel_selection,
                native_stopped: &mut native_stopped,
            })
        })();
        if !native_stopped {
            let stop_result = unsafe { client.Stop() };
            if let Err(err) = stop_result {
                if prewarm_result.is_ok() {
                    return Err(format!("WASAPI Stop failed: {err}"));
                }
            }
        }
        prewarm_result
    })();

    unsafe {
        CoUninitialize();
    }
    result
}

#[cfg(windows)]
#[allow(clippy::too_many_arguments)]
fn pump_wasapi_capture(
    pipe_handle: HANDLE,
    request: &CaptureRequest,
    stop_rx: &mpsc::Receiver<()>,
    audio_client: &IAudioClient,
    capture_client: &IAudioCaptureClient,
    mix_format: WasapiMixFormat,
    stats: &mut CaptureWriterStats,
    stream_started_micros: u64,
    initial_sequence: u64,
    use_live_prebuffer: bool,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
    native_stopped: &mut bool,
) -> Result<(), String> {
    let mut converter = WasapiPcmConverter::with_channel_selection(
        mix_format,
        request,
        microphone_channel_selection,
    );
    let loopback = request.capture_kind.eq_ignore_ascii_case("loopback");
    let loopback_frame_interval = Duration::from_secs_f64(
        f64::from(request.block_size) / f64::from(request.sample_rate.max(1)),
    );
    let mut next_loopback_frame_at = Instant::now() + loopback_frame_interval;
    let prebuffer_frame_target = if use_live_prebuffer {
        requested_prebuffer_frame_count(request)
    } else {
        0
    };
    let mut sequence = initial_sequence;
    let mut prebuffer_frames_written = 0_u32;
    let mut stop_requested = false;
    loop {
        if !stop_requested {
            match stop_rx.try_recv() {
                Ok(()) | Err(TryRecvError::Disconnected) => {
                    unsafe { audio_client.Stop() }
                        .map_err(|error| format!("WASAPI Stop failed: {error}"))?;
                    *native_stopped = true;
                    stop_requested = true;
                }
                Err(TryRecvError::Empty) => {}
            }
        }

        let mut packet_frames = unsafe { capture_client.GetNextPacketSize() }
            .map_err(|err| format!("WASAPI GetNextPacketSize failed: {err}"))?;
        if packet_frames == 0 {
            if stop_requested {
                if let Some(payload) = converter.drain_partial_block() {
                    write_wasapi_capture_frame(
                        pipe_handle,
                        request,
                        payload,
                        0,
                        stream_started_micros,
                        &mut sequence,
                        stats,
                    )?;
                }
                return Ok(());
            }
            let now = Instant::now();
            if loopback && now >= next_loopback_frame_at {
                let payload = vec![
                    0_u8;
                    request.block_size as usize
                        * request.channels as usize
                        * std::mem::size_of::<i16>()
                ];
                write_wasapi_capture_frame(
                    pipe_handle,
                    request,
                    payload,
                    0,
                    stream_started_micros,
                    &mut sequence,
                    stats,
                )?;
                next_loopback_frame_at = advance_loopback_frame_deadline(
                    next_loopback_frame_at,
                    now,
                    loopback_frame_interval,
                );
            }
            thread::sleep(Duration::from_millis(5));
            continue;
        }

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
            let blocks = converter.push_packet(data_ptr.cast_const(), frames_to_read, silent);
            let release_result = unsafe { capture_client.ReleaseBuffer(frames_to_read) };
            release_result.map_err(|err| format!("WASAPI ReleaseBuffer failed: {err}"))?;
            for payload in blocks? {
                let flags = if prebuffer_frames_written < prebuffer_frame_target {
                    prebuffer_frames_written = prebuffer_frames_written.saturating_add(1);
                    AUDIO_FRAME_FLAG_PREBUFFER
                } else {
                    0
                };
                write_wasapi_capture_frame(
                    pipe_handle,
                    request,
                    payload,
                    flags,
                    stream_started_micros,
                    &mut sequence,
                    stats,
                )?;
                if loopback {
                    next_loopback_frame_at = Instant::now() + loopback_frame_interval;
                }
            }
            packet_frames = unsafe { capture_client.GetNextPacketSize() }
                .map_err(|err| format!("WASAPI GetNextPacketSize failed: {err}"))?;
        }
    }
}
