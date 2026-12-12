fn provider_replay_fixture_live_block_count(
    request: &CaptureRequest,
    pcm_fixture: Option<&[u8]>,
) -> Result<Option<u64>, String> {
    if !request.provider_replay_fixture_exact_end {
        return Ok(None);
    }
    if !request.capture_kind.eq_ignore_ascii_case("microphone")
        || request.sample_rate != 48_000
        || request.channels != 1
    {
        return Err(
            "provider replay fixture exact end requires a valid microphone PCM fixture".to_string(),
        );
    }
    let fixture = pcm_fixture.ok_or_else(|| {
        "provider replay fixture exact end requires a valid microphone PCM fixture".to_string()
    })?;
    if fixture.is_empty() {
        return Err(
            "provider replay fixture exact end requires a valid microphone PCM fixture".to_string(),
        );
    }
    let bytes_per_block = usize::from(request.channels)
        .checked_mul(request.block_size as usize)
        .and_then(|sample_count| sample_count.checked_mul(2))
        .filter(|value| *value > 0)
        .ok_or_else(|| "provider replay fixture exact end block size is invalid".to_string())?;
    let block_count = fixture.len().div_ceil(bytes_per_block);
    let block_count = u64::try_from(block_count)
        .map_err(|_| "provider replay fixture exact end block count overflow".to_string())?;
    Ok(Some(block_count))
}

fn synthetic_frame_payload(
    request: &CaptureRequest,
    sequence: u64,
    pcm_fixture: Option<&[u8]>,
) -> Vec<u8> {
    let sample_count = usize::from(request.channels) * request.block_size as usize;
    let payload_bytes = sample_count.saturating_mul(2);
    if let Some(fixture) = pcm_fixture {
        let mut payload = vec![0_u8; payload_bytes];
        let offset = u64::try_from(payload_bytes)
            .ok()
            .and_then(|frame_bytes| sequence.checked_mul(frame_bytes))
            .and_then(|value| usize::try_from(value).ok());
        if let Some(offset) = offset.filter(|offset| *offset < fixture.len()) {
            let available = fixture.len() - offset;
            let copy_len = available.min(payload.len());
            payload[..copy_len].copy_from_slice(&fixture[offset..offset + copy_len]);
        }
        return payload;
    }
    if !synthetic_signal_enabled() {
        return vec![0_u8; payload_bytes];
    }
    let sample_rate = f64::from(request.sample_rate.max(1));
    let channels = usize::from(request.channels.max(1));
    let mut payload = Vec::with_capacity(sample_count * 2);
    for frame_index in 0..request.block_size as usize {
        let absolute_index = sequence
            .saturating_mul(u64::from(request.block_size))
            .saturating_add(frame_index as u64);
        let time = absolute_index as f64 / sample_rate;
        let render = (2.0 * std::f64::consts::PI * 660.0 * time).sin() * 6_000.0;
        let sample = if request.capture_kind == "loopback" {
            render
        } else {
            let near_end = (2.0 * std::f64::consts::PI * 220.0 * time).sin() * 4_000.0;
            let delayed_time = (time - 0.08).max(0.0);
            let echo = (2.0 * std::f64::consts::PI * 660.0 * delayed_time).sin() * 2_400.0;
            near_end + echo
        };
        let pcm = sample
            .round()
            .clamp(f64::from(i16::MIN), f64::from(i16::MAX)) as i16;
        for _ in 0..channels {
            payload.extend_from_slice(&pcm.to_le_bytes());
        }
    }
    payload
}

fn wasapi_capture_enabled() -> bool {
    if env_flag_enabled(env::var(DISABLE_WASAPI_CAPTURE_ENV).ok().as_deref()) {
        return false;
    }
    if synthetic_capture_enabled() {
        return env_flag_enabled(env::var(WASAPI_CAPTURE_ENV).ok().as_deref());
    }
    true
}

fn env_flag_enabled(raw: Option<&str>) -> bool {
    matches!(
        raw.unwrap_or_default().trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on" | "enabled"
    )
}

fn valid_provider_replay_run_id() -> bool {
    env::var(PROVIDER_REPLAY_RUN_ID_ENV)
        .ok()
        .and_then(|raw| Uuid::parse_str(raw.trim()).ok())
        .is_some_and(|run_id| !run_id.is_nil())
}

fn validate_provider_replay_fixture_exact_end_route(
    request: &CaptureRequest,
    synthetic_route: bool,
    has_adopted_prebuffer: bool,
) -> Result<(), String> {
    if !request.provider_replay_fixture_exact_end {
        return Ok(());
    }
    if !synthetic_route || !synthetic_capture_enabled() {
        return Err("provider replay fixture exact end requires synthetic capture".to_string());
    }
    if !valid_provider_replay_run_id() {
        return Err(format!(
            "provider replay fixture exact end requires a valid non-nil {PROVIDER_REPLAY_RUN_ID_ENV}"
        ));
    }
    if !request.prewarm_id.trim().is_empty() || has_adopted_prebuffer {
        return Err(
            "provider replay fixture exact end forbids prewarm and adopted prebuffer".to_string(),
        );
    }
    Ok(())
}

#[cfg(windows)]
fn start_synthetic_capture_impl(
    request: CaptureRequest,
    mut adopted_prewarm: Option<(AdoptedPrewarm, Value)>,
) -> Result<(CaptureSession, Value), String> {
    validate_provider_replay_fixture_exact_end_route(&request, true, adopted_prewarm.is_some())?;
    let synthetic_pcm_fixture = load_synthetic_pcm_fixture(&request)?;
    let exact_fixture_live_blocks =
        provider_replay_fixture_live_block_count(&request, synthetic_pcm_fixture.as_deref())?;
    let synthetic_speech_fixture = synthetic_pcm_fixture.is_some();
    let synthetic_speech_fixture_bytes = synthetic_pcm_fixture
        .as_ref()
        .map(|payload| payload.len() as u64)
        .unwrap_or_default();
    let stream_id = Uuid::new_v4().simple().to_string();
    let pipe_path = format!(r"\\.\pipe\scriber-audio-{stream_id}");
    let pipe_handle = create_frame_pipe(&pipe_path)?;
    let (stop_tx, stop_rx) = mpsc::channel();
    let writer_request = request.clone();
    #[cfg(test)]
    let test_burst = tests::meeting_pipe_fixture();
    let pipe_handle_value = pipe_handle as isize;
    let adopted_blocks = adopted_prewarm
        .as_mut()
        .map(|(adopted, _)| std::mem::take(&mut adopted.blocks))
        .unwrap_or_default();
    let join_handle = thread::Builder::new()
        .name("scriber-audio-synthetic-frame-pipe".to_string())
        .spawn(move || {
            run_synthetic_frame_pipe_writer(
                pipe_handle_value as HANDLE,
                #[cfg(test)]
                test_burst,
                writer_request,
                stop_rx,
                adopted_blocks,
                synthetic_pcm_fixture,
                exact_fixture_live_blocks,
            )
        })
        .map_err(|err| {
            unsafe {
                CloseHandle(pipe_handle);
            }
            format!("synthetic frame-pipe writer thread spawn failed: {err}")
        })?;
    let session = CaptureSession {
        stream_id: stream_id.clone(),
        source: "synthetic-frame-pipe",
        worker: CaptureSessionWorker::Dedicated {
            stop_tx,
            join_handle: Some(join_handle),
        },
        started_at: Instant::now(),
    };
    let payload = json!({
        "sidecar": SIDECAR_NAME,
        "captureAvailable": true,
        "syntheticFramePipe": true,
        "syntheticSpeechFixture": synthetic_speech_fixture,
        "syntheticSpeechFixtureBytes": synthetic_speech_fixture_bytes,
        "providerReplayFixtureExactEndAccepted": request.provider_replay_fixture_exact_end,
        "source": "synthetic-frame-pipe",
        "streamId": stream_id,
        "framePipe": pipe_path,
        "sampleRate": request.sample_rate,
        "channels": request.channels,
        "captureChannels": request.channels,
        "sampleFormat": "pcm_i16_le",
        "nativeEndpointIdHash": Value::Null,
        "adoptedPrewarm": adopted_prewarm_payload(adopted_prewarm.as_ref()),
        "endpointSelection": endpoint_selection_payload(
            &request,
            Value::Null,
            "synthetic",
            false,
            Value::String("syntheticCaptureHasNoNativeEndpoint".to_string()),
        ),
        "requestedFormat": request.to_payload(),
        "acceptedAudioPreparation": request.accepted_audio_preparation_payload(),
        "audioFrameProtocol": audio_frame_protocol_payload(),
    });
    Ok((session, payload))
}

#[cfg(not(windows))]
fn start_synthetic_capture_impl(
    _request: CaptureRequest,
    _adopted_prewarm: Option<(AdoptedPrewarm, Value)>,
) -> Result<(CaptureSession, Value), String> {
    Err("synthetic frame-pipe capture is only implemented on Windows".to_string())
}

fn start_wasapi_replacement_with_adopted_prewarm(
    request: CaptureRequest,
    prewarm_session: Box<PrewarmSession>,
    fallback_reason: &str,
) -> Result<(CaptureSession, Value), String> {
    let adopted = match prewarm_session.begin_handoff() {
        Ok(adopted) => adopted,
        Err(error) => {
            prewarm_session.request_stop();
            return Err(format!(
                "{fallback_reason}: replacement prewarm handoff failed: {error}"
            ));
        }
    };
    let pending_stop_payload = json!({
        "sidecar": SIDECAR_NAME,
        "stopped": false,
        "prewarmId": adopted.prewarm_id,
        "reason": "pendingCaptureReady",
        "source": adopted.source,
    });
    start_wasapi_capture_impl(
        request,
        Some((adopted, pending_stop_payload)),
        Some(*prewarm_session),
    )
    .map(|(session, mut payload)| {
        patch_wasapi_promotion_fallback(&mut payload, fallback_reason);
        (session, payload)
    })
}

fn start_wasapi_cold_replacement_with_overlap(
    request: CaptureRequest,
    mut prewarm_session: Box<PrewarmSession>,
    fallback_reason: &str,
) -> Result<(CaptureSession, Value), String> {
    // Keep the existing prewarm IAudioClient running until the replacement is
    // ready.  The old audio is intentionally not replayed when endpoint or
    // format compatibility is uncertain, but Windows keeps a continuous
    // microphone-privacy indication across the replacement.
    match start_wasapi_capture_impl(request, None, None) {
        Ok((session, mut payload)) => {
            let stop_payload = prewarm_session.stop_bounded(
                "inPlacePromotionColdFallback",
                PROMOTED_CAPTURE_STOP_JOIN_TIMEOUT,
            );
            patch_wasapi_promotion_fallback(&mut payload, fallback_reason);
            if let Value::Object(root) = &mut payload {
                root.insert("prewarmFallbackStop".to_string(), stop_payload);
            }
            Ok((session, payload))
        }
        Err(error) => {
            prewarm_session.request_stop();
            Err(error)
        }
    }
}

fn patch_wasapi_promotion_fallback(payload: &mut Value, reason: &str) {
    if let Value::Object(root) = payload {
        root.insert("wasapiClientReused".to_string(), Value::Bool(false));
        root.insert(
            "handoffMode".to_string(),
            Value::String("replacement-wasapi-client".to_string()),
        );
        root.insert(
            "prewarmPromotionFallbackReason".to_string(),
            Value::String(reason.chars().take(96).collect()),
        );
    }
}

fn wasapi_promoted_capture_payload(
    stream_id: &str,
    pipe_path: &str,
    request: &CaptureRequest,
    prewarm_session: &PrewarmSession,
    accepted: PrewarmPromotionAccepted,
) -> Value {
    let pending_transition = json!({
        "stopped": false,
        "reason": "promotedInPlace",
        "source": prewarm_session.source,
        "physicalClientReused": true,
    });
    let adopted_prewarm = json!({
        "prewarmId": prewarm_session.prewarm_id.clone(),
        "source": prewarm_session.source,
        "blocks": accepted.blocks,
        "audioFrames": accepted.audio_frames,
        "payloadBytes": accepted.payload_bytes,
        "adopted": true,
        "stop": pending_transition,
        "nativeEndpointIdHash": prewarm_session.native_endpoint_id_hash.clone(),
        "endpointSelection": prewarm_session.endpoint_selection.clone(),
        "mixFormat": prewarm_session.mix_format_payload.clone(),
        "resampler": prewarm_session.resampler_payload.clone(),
        "handoffMode": IN_PLACE_PREWARM_HANDOFF_MODE,
    });
    json!({
        "sidecar": SIDECAR_NAME,
        "captureAvailable": true,
        "wasapiCapture": true,
        "syntheticFramePipe": false,
        "providerReplayFixtureExactEndAccepted": false,
        "source": "wasapi-capture",
        "streamId": stream_id,
        "framePipe": pipe_path,
        "sampleRate": request.sample_rate,
        "channels": request.channels,
        "captureChannels": request.channels,
        "sampleFormat": "pcm_i16_le",
        "nativeEndpointIdHash": prewarm_session.native_endpoint_id_hash.clone(),
        "adoptedPrewarm": adopted_prewarm,
        "endpointSelection": prewarm_session.endpoint_selection.clone(),
        "requestedFormat": request.to_payload(),
        "acceptedAudioPreparation": request.accepted_audio_preparation_payload(),
        "audioFrameProtocol": audio_frame_protocol_payload(),
        "mixFormat": prewarm_session.mix_format_payload.clone(),
        "resampler": prewarm_session.resampler_payload.clone(),
        "wasapiReadyDeferred": false,
        "firstFramesFromAdoptedPrewarm": true,
        "wasapiClientReused": true,
        "handoffMode": IN_PLACE_PREWARM_HANDOFF_MODE,
    })
}

#[cfg(windows)]
fn start_wasapi_promoted_capture(
    request: CaptureRequest,
    prewarm_session: Box<PrewarmSession>,
) -> Result<(CaptureSession, Value), (PrewarmPromotionFailure, Box<PrewarmSession>)> {
    if let Err(reason) = validate_prewarm_promotion_format(&prewarm_session.request, &request) {
        return Err((
            PrewarmPromotionFailure::new(reason, PrewarmPromotionFallback::ColdWithOverlap),
            prewarm_session,
        ));
    }

    let current_endpoint_id_hash = match resolve_promotion_endpoint_hash(request.clone()) {
        Ok(hash) => hash,
        Err(failure) => return Err((failure, prewarm_session)),
    };
    if let Err(reason) = validate_in_place_endpoint_hashes(
        &prewarm_session.native_endpoint_id_hash,
        &current_endpoint_id_hash,
    ) {
        return Err((
            PrewarmPromotionFailure::new(reason, PrewarmPromotionFallback::ColdWithOverlap),
            prewarm_session,
        ));
    }

    let stream_id = Uuid::new_v4().simple().to_string();
    let pipe_path = format!(r"\\.\pipe\scriber-audio-{stream_id}");
    let pipe = match create_frame_pipe(&pipe_path) {
        Ok(handle) => PromotionPipeHandle::new(handle as isize),
        Err(_error) => {
            return Err((
                PrewarmPromotionFailure::new(
                    "prewarmPromotionPipeCreateFailed",
                    PrewarmPromotionFallback::AdoptWithOverlap,
                ),
                prewarm_session,
            ))
        }
    };
    let (accepted_tx, accepted_rx) = mpsc::channel();
    let decision = Arc::new(PrewarmPromotionDecision::default());
    let command = PrewarmWorkerCommand::Promote(Box::new(PrewarmPromotionRequest {
        pipe,
        request: request.clone(),
        current_endpoint_id_hash,
        decision: Arc::clone(&decision),
        accepted_tx,
    }));
    if prewarm_session.control_tx.send(command).is_err() {
        return Err((
            PrewarmPromotionFailure::new(
                "prewarmPromotionWorkerUnavailable",
                PrewarmPromotionFallback::AdoptWithOverlap,
            ),
            prewarm_session,
        ));
    }
    prewarm_session.signal_worker();

    let accepted = match accepted_rx.recv_timeout(PREWARM_PROMOTION_ACCEPT_TIMEOUT) {
        Ok(Ok(accepted)) => accepted,
        Ok(Err(failure)) => return Err((failure, prewarm_session)),
        Err(mpsc::RecvTimeoutError::Timeout) if decision.cancel_if_pending() => {
            return Err((
                PrewarmPromotionFailure::new(
                    "prewarmPromotionAcceptanceTimeout",
                    PrewarmPromotionFallback::AdoptWithOverlap,
                ),
                prewarm_session,
            ));
        }
        Err(mpsc::RecvTimeoutError::Disconnected) if decision.cancel_if_pending() => {
            return Err((
                PrewarmPromotionFailure::new(
                    "prewarmPromotionAcceptanceChannelClosed",
                    PrewarmPromotionFallback::AdoptWithOverlap,
                ),
                prewarm_session,
            ));
        }
        Err(_) => {
            // ACCEPTED won the atomic race. The worker may already have moved
            // the rolling prefix into the promoted state, so a replacement is
            // no longer safe. Give the completion message one short bounded
            // grace period, then abort instead of silently losing that prefix.
            match accepted_rx.recv_timeout(PREWARM_PROMOTION_ACCEPTED_COMPLETION_TIMEOUT) {
                Ok(Ok(accepted)) => accepted,
                Ok(Err(failure)) => return Err((failure, prewarm_session)),
                Err(_) => {
                    prewarm_session.request_stop();
                    return Err((
                        PrewarmPromotionFailure::new(
                            "prewarmPromotionAcceptedCompletionTimeout",
                            PrewarmPromotionFallback::Abort,
                        ),
                        prewarm_session,
                    ));
                }
            }
        }
    };
    let payload = wasapi_promoted_capture_payload(
        &stream_id,
        &pipe_path,
        &request,
        &prewarm_session,
        accepted,
    );
    let session = CaptureSession {
        stream_id,
        source: "wasapi-capture",
        worker: CaptureSessionWorker::PromotedPrewarm(prewarm_session),
        started_at: Instant::now(),
    };
    Ok((session, payload))
}

#[cfg(windows)]
fn resolve_promotion_endpoint_hash(
    request: CaptureRequest,
) -> Result<Value, PrewarmPromotionFailure> {
    let Some(resolver_lease) = PromotionEndpointResolverLease::try_acquire() else {
        return Err(PrewarmPromotionFailure::new(
            "prewarmPromotionEndpointResolverBusy",
            PrewarmPromotionFallback::AdoptWithOverlap,
        ));
    };
    let (result_tx, result_rx) = mpsc::channel();
    thread::Builder::new()
        .name("scriber-audio-promotion-endpoint".to_string())
        .spawn(move || {
            // Keep the single-flight lease in the worker, including after the
            // caller's 300 ms deadline. A stuck COM call therefore permits no
            // second detached resolver thread; later captures take the bounded
            // overlap fallback until this worker exits or the process restarts.
            let _resolver_lease = resolver_lease;
            let result = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
                .ok()
                .map_err(|error| format!("promotion endpoint COM initialization failed: {error}"))
                .and_then(|_| {
                    let result = (|| -> Result<Value, String> {
                        let enumerator: IMMDeviceEnumerator =
                            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                                .map_err(|error| {
                                    format!(
                                        "promotion endpoint enumerator creation failed: {error}"
                                    )
                                })?;
                        select_wasapi_capture_device(&enumerator, &request)
                            .map(|selected| selected.endpoint_id_hash)
                    })();
                    unsafe {
                        CoUninitialize();
                    }
                    result
                });
            let _ = result_tx.send(result);
        })
        .map_err(|_| {
            PrewarmPromotionFailure::new(
                "prewarmPromotionEndpointResolverUnavailable",
                PrewarmPromotionFallback::AdoptWithOverlap,
            )
        })?;

    match result_rx.recv_timeout(PREWARM_PROMOTION_ENDPOINT_RESOLUTION_TIMEOUT) {
        Ok(Ok(endpoint_id_hash)) => Ok(endpoint_id_hash),
        Ok(Err(_)) => Err(PrewarmPromotionFailure::new(
            "prewarmPromotionEndpointResolutionFailed",
            PrewarmPromotionFallback::AdoptWithOverlap,
        )),
        Err(mpsc::RecvTimeoutError::Timeout) => Err(PrewarmPromotionFailure::new(
            "prewarmPromotionEndpointResolutionTimeout",
            PrewarmPromotionFallback::AdoptWithOverlap,
        )),
        Err(mpsc::RecvTimeoutError::Disconnected) => Err(PrewarmPromotionFailure::new(
            "prewarmPromotionEndpointResolverDisconnected",
            PrewarmPromotionFallback::AdoptWithOverlap,
        )),
    }
}

#[cfg(not(windows))]
fn start_wasapi_promoted_capture(
    _request: CaptureRequest,
    prewarm_session: Box<PrewarmSession>,
) -> Result<(CaptureSession, Value), (PrewarmPromotionFailure, Box<PrewarmSession>)> {
    Err((
        PrewarmPromotionFailure::new(
            "prewarmPromotionUnsupportedPlatform",
            PrewarmPromotionFallback::Abort,
        ),
        prewarm_session,
    ))
}

#[cfg(windows)]
fn start_wasapi_capture_impl(
    request: CaptureRequest,
    mut adopted_prewarm: Option<(AdoptedPrewarm, Value)>,
    mut deferred_prewarm_session: Option<PrewarmSession>,
) -> Result<(CaptureSession, Value), String> {
    let stream_id = Uuid::new_v4().simple().to_string();
    let pipe_path = format!(r"\\.\pipe\scriber-audio-{stream_id}");
    let pipe_handle = match create_frame_pipe(&pipe_path) {
        Ok(pipe_handle) => pipe_handle,
        Err(err) => {
            let _ =
                stop_deferred_prewarm_session(&mut deferred_prewarm_session, "captureStartFailed");
            return Err(err);
        }
    };
    let (stop_tx, stop_rx) = mpsc::channel();
    let (ready_tx, ready_rx) = mpsc::channel();
    let writer_request = request.clone();
    let writer_pipe_path = pipe_path.clone();
    let pipe_handle_value = pipe_handle as isize;
    let microphone_channel_selection = adopted_prewarm
        .as_ref()
        .map(|(adopted, _)| Arc::clone(&adopted.microphone_channel_selection))
        .unwrap_or_else(|| Arc::new(Mutex::new(MicrophoneChannelSelectionState::default())));
    let adopted_native_endpoint_id_hash = adopted_prewarm
        .as_ref()
        .map(|(adopted, _)| adopted.native_endpoint_id_hash.clone())
        .unwrap_or(Value::Null);
    let adopted_blocks = adopted_prewarm
        .as_mut()
        .map(|(adopted, _)| std::mem::take(&mut adopted.blocks))
        .unwrap_or_default();
    let defer_wasapi_ready = deferred_prewarm_session.is_some();
    let writer_deferred_prewarm_session = if defer_wasapi_ready {
        deferred_prewarm_session.take()
    } else {
        None
    };
    // Keep a recoverable owner outside the closure until thread creation has
    // succeeded. If Windows refuses to spawn the writer, dropping the closure
    // must not detach the still-running prewarm worker.
    let deferred_prewarm_holder = Arc::new(Mutex::new(writer_deferred_prewarm_session));
    let writer_deferred_prewarm_holder = Arc::clone(&deferred_prewarm_holder);
    let join_handle = thread::Builder::new()
        .name("scriber-audio-wasapi-frame-pipe".to_string())
        .spawn(move || {
            let writer_deferred_prewarm_session = writer_deferred_prewarm_holder
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .take();
            run_wasapi_capture_writer(
                pipe_handle_value as HANDLE,
                writer_pipe_path,
                writer_request,
                stop_rx,
                ready_tx,
                adopted_blocks,
                adopted_native_endpoint_id_hash,
                defer_wasapi_ready,
                microphone_channel_selection,
                writer_deferred_prewarm_session,
            )
        })
        .map_err(|err| {
            unsafe {
                CloseHandle(pipe_handle);
            }
            let mut holder = deferred_prewarm_holder
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let _ = stop_deferred_prewarm_session(&mut holder, "captureStartFailed");
            format!("WASAPI frame-pipe writer thread spawn failed: {err}")
        })?;

    if defer_wasapi_ready {
        let session = CaptureSession {
            stream_id: stream_id.clone(),
            source: "wasapi-capture",
            worker: CaptureSessionWorker::Dedicated {
                stop_tx,
                join_handle: Some(join_handle),
            },
            started_at: Instant::now(),
        };
        let payload = wasapi_capture_payload(
            &stream_id,
            &pipe_path,
            &request,
            adopted_prewarm.as_ref(),
            None,
            true,
        );
        return Ok((session, payload));
    }

    let ready = match ready_rx.recv_timeout(Duration::from_secs(3)) {
        Ok(Ok(ready)) => ready,
        Ok(Err(err)) => {
            let _ = stop_tx.send(());
            let _ = join_handle.join();
            return Err(err);
        }
        Err(err) => {
            let _ = stop_tx.send(());
            let _ = join_handle.join();
            return Err(format!("WASAPI capture did not become ready: {err}"));
        }
    };

    let session = CaptureSession {
        stream_id: stream_id.clone(),
        source: "wasapi-capture",
        worker: CaptureSessionWorker::Dedicated {
            stop_tx,
            join_handle: Some(join_handle),
        },
        started_at: Instant::now(),
    };
    let payload = wasapi_capture_payload(
        &stream_id,
        &pipe_path,
        &request,
        adopted_prewarm.as_ref(),
        Some(ready),
        false,
    );
    Ok((session, payload))
}

#[cfg(not(windows))]
fn start_wasapi_capture_impl(
    _request: CaptureRequest,
    _adopted_prewarm: Option<(AdoptedPrewarm, Value)>,
    _deferred_prewarm_session: Option<PrewarmSession>,
) -> Result<(CaptureSession, Value), String> {
    Err("WASAPI capture is only implemented on Windows".to_string())
}

#[cfg(windows)]
fn wasapi_capture_payload(
    stream_id: &str,
    pipe_path: &str,
    request: &CaptureRequest,
    adopted_prewarm: Option<&(AdoptedPrewarm, Value)>,
    ready: Option<WasapiReady>,
    wasapi_ready_deferred: bool,
) -> Value {
    let (native_endpoint_id_hash, endpoint_selection, mix_format, resampler) =
        if let Some(ready) = ready {
            let resampler = json!({
                "sourceSampleRate": ready.mix_format.sample_rate,
                "targetSampleRate": request.sample_rate,
                "sourceChannels": ready.mix_format.channels,
                "targetChannels": request.channels,
                "method": "nearest",
            });
            (
                ready.endpoint_id_hash,
                ready.endpoint_selection,
                ready.mix_format.to_payload(),
                resampler,
            )
        } else {
            let adopted = adopted_prewarm.map(|(adopted, _)| adopted);
            let requested_endpoint = if request.native_endpoint_id_hash.trim().is_empty() {
                Value::Null
            } else {
                Value::String(request.native_endpoint_id_hash.clone())
            };
            let native_endpoint = adopted
                .map(|adopted| adopted.native_endpoint_id_hash.clone())
                .filter(|value| !value.is_null())
                .unwrap_or_else(|| requested_endpoint.clone());
            let endpoint_selection = adopted
                .map(|adopted| adopted.endpoint_selection.clone())
                .filter(|value| !value.is_null())
                .unwrap_or_else(|| {
                    endpoint_selection_payload(
                        request,
                        native_endpoint.clone(),
                        "deferredUntilCaptureReady",
                        is_default_device_preference(&request.device_preference),
                        Value::String("wasapiReadyDeferredUntilLiveCapture".to_string()),
                    )
                });
            let mix_format = adopted
                .map(|adopted| adopted.mix_format_payload.clone())
                .filter(|value| !value.is_null())
                .unwrap_or(Value::Null);
            let resampler = adopted
                .map(|adopted| adopted.resampler_payload.clone())
                .filter(|value| !value.is_null())
                .unwrap_or(Value::Null);
            (native_endpoint, endpoint_selection, mix_format, resampler)
        };

    json!({
        "sidecar": SIDECAR_NAME,
        "captureAvailable": true,
        "wasapiCapture": true,
        "syntheticFramePipe": false,
        "providerReplayFixtureExactEndAccepted": false,
        "source": "wasapi-capture",
        "streamId": stream_id,
        "framePipe": pipe_path,
        "sampleRate": request.sample_rate,
        "channels": request.channels,
        "captureChannels": request.channels,
        "sampleFormat": "pcm_i16_le",
        "nativeEndpointIdHash": native_endpoint_id_hash,
        "adoptedPrewarm": adopted_prewarm_payload(adopted_prewarm),
        "endpointSelection": endpoint_selection,
        "requestedFormat": request.to_payload(),
        "acceptedAudioPreparation": request.accepted_audio_preparation_payload(),
        "audioFrameProtocol": audio_frame_protocol_payload(),
        "mixFormat": mix_format,
        "resampler": resampler,
        "wasapiReadyDeferred": wasapi_ready_deferred,
        "firstFramesFromAdoptedPrewarm": wasapi_ready_deferred,
        "wasapiClientReused": false,
        "handoffMode": if adopted_prewarm.is_some() {
            "overlap-capture-start-before-prewarm-stop"
        } else {
            "replacement-wasapi-client"
        },
    })
}

#[cfg(windows)]
#[derive(Debug, Clone)]
struct WasapiReady {
    endpoint_id_hash: Value,
    endpoint_selection: Value,
    mix_format: WasapiMixFormat,
}

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum WasapiSampleFormat {
    Float32,
    Pcm16,
    Pcm32,
}

#[cfg(windows)]
impl WasapiSampleFormat {
    fn as_str(self) -> &'static str {
        match self {
            Self::Float32 => "float32",
            Self::Pcm16 => "pcm16",
            Self::Pcm32 => "pcm32",
        }
    }
}

#[cfg(windows)]
#[derive(Debug, Clone)]
struct WasapiMixFormat {
    format_tag: u16,
    channels: u16,
    sample_rate: u32,
    average_bytes_per_second: u32,
    block_align: u16,
    bits_per_sample: u16,
    extra_size: u16,
    sample_format: WasapiSampleFormat,
}

#[cfg(windows)]
impl WasapiMixFormat {
    fn to_payload(&self) -> Value {
        json!({
            "formatTag": self.format_tag,
            "channels": self.channels,
            "sampleRate": self.sample_rate,
            "averageBytesPerSecond": self.average_bytes_per_second,
            "blockAlign": self.block_align,
            "bitsPerSample": self.bits_per_sample,
            "extraSize": self.extra_size,
            "sampleFormat": self.sample_format.as_str(),
        })
    }
}

#[cfg(windows)]
const MICROPHONE_CHANNEL_SWITCH_ENERGY_RATIO: f64 = 1.35;

#[derive(Debug, Default)]
struct MicrophoneChannelSelectionState {
    selected_channel: Option<usize>,
}

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum WasapiChannelMixPolicy {
    StrongestMicrophoneChannel,
    AverageAllChannels,
}

#[cfg(windows)]
struct WasapiPcmConverter {
    source: WasapiMixFormat,
    target_sample_rate: u32,
    target_channels: u16,
    block_size: u32,
    channel_mix_policy: WasapiChannelMixPolicy,
    microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
    channel_energy: Vec<f64>,
    mono_buffer: Vec<f32>,
    next_source_index: f64,
    pending_samples: Vec<i16>,
}

#[cfg(windows)]
impl WasapiPcmConverter {
    #[cfg(test)]
    fn new(source: WasapiMixFormat, request: &CaptureRequest) -> Self {
        Self::with_channel_selection(
            source,
            request,
            Arc::new(Mutex::new(MicrophoneChannelSelectionState::default())),
        )
    }

    fn with_channel_selection(
        source: WasapiMixFormat,
        request: &CaptureRequest,
        microphone_channel_selection: Arc<Mutex<MicrophoneChannelSelectionState>>,
    ) -> Self {
        let channel_mix_policy = if request.capture_kind.eq_ignore_ascii_case("loopback") {
            WasapiChannelMixPolicy::AverageAllChannels
        } else {
            WasapiChannelMixPolicy::StrongestMicrophoneChannel
        };
        let source_channels = usize::from(source.channels);
        Self {
            source,
            target_sample_rate: request.sample_rate,
            target_channels: request.channels,
            block_size: request.block_size,
            channel_mix_policy,
            microphone_channel_selection,
            channel_energy: vec![0.0; source_channels],
            mono_buffer: Vec::new(),
            next_source_index: 0.0,
            pending_samples: Vec::new(),
        }
    }

    fn push_packet(
        &mut self,
        data: *const u8,
        frame_count: u32,
        silent: bool,
    ) -> Result<Vec<Vec<u8>>, String> {
        // Prewarm must retain independent blocks until adoption. Live capture
        // can instead reuse its byte buffer after each synchronous pipe write.
        self.convert_packet(data, frame_count, silent)?;
        let mut blocks = Vec::new();
        self.drain_complete_blocks_into(&mut Vec::new(), |payload| {
            blocks.push(std::mem::take(payload));
            Ok(())
        })?;
        Ok(blocks)
    }

    fn convert_packet(
        &mut self,
        data: *const u8,
        frame_count: u32,
        silent: bool,
    ) -> Result<(), String> {
        if frame_count == 0 {
            return Ok(());
        }
        if silent {
            self.mono_buffer
                .extend(std::iter::repeat_n(0.0, frame_count as usize));
        } else {
            let byte_len = frame_count as usize * usize::from(self.source.block_align);
            let bytes = unsafe { std::slice::from_raw_parts(data, byte_len) };
            self.decode_interleaved_to_mono(bytes, frame_count as usize)?;
        }
        self.resample_pending();
        Ok(())
    }

    fn decode_interleaved_to_mono(
        &mut self,
        bytes: &[u8],
        frame_count: usize,
    ) -> Result<(), String> {
        let channels = usize::from(self.source.channels);
        if channels == 0 {
            return Err("WASAPI mix format returned zero channels".to_string());
        }
        let sample_bytes = usize::from(self.source.bits_per_sample / 8);
        if sample_bytes == 0 {
            return Err("WASAPI mix format returned invalid sample size".to_string());
        }
        let expected = frame_count
            .saturating_mul(channels)
            .saturating_mul(sample_bytes);
        if bytes.len() < expected {
            return Err(format!(
                "WASAPI packet too short: expected {expected} bytes, got {}",
                bytes.len()
            ));
        }

        if channels == 1 {
            // A mono microphone always selects channel zero. Keep the handoff
            // state without decoding the entire packet twice to rank it.
            if self.channel_mix_policy == WasapiChannelMixPolicy::StrongestMicrophoneChannel {
                self.microphone_channel_selection
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner())
                    .selected_channel = Some(0);
            }
            let format = self.source.sample_format;
            self.mono_buffer.extend(
                (0..frame_count).map(|i| decode_wasapi_sample(bytes, i * sample_bytes, format)),
            );
            return Ok(());
        }

        match self.channel_mix_policy {
            WasapiChannelMixPolicy::AverageAllChannels => {
                for frame in 0..frame_count {
                    let mut sum = 0.0_f32;
                    for channel in 0..channels {
                        sum += decode_wasapi_sample(
                            bytes,
                            (frame * channels + channel) * sample_bytes,
                            self.source.sample_format,
                        );
                    }
                    self.mono_buffer.push(sum / channels as f32);
                }
            }
            WasapiChannelMixPolicy::StrongestMicrophoneChannel => {
                self.channel_energy.fill(0.0);
                for frame in 0..frame_count {
                    for channel in 0..channels {
                        let sample = decode_wasapi_sample(
                            bytes,
                            (frame * channels + channel) * sample_bytes,
                            self.source.sample_format,
                        );
                        self.channel_energy[channel] += f64::from(sample).powi(2);
                    }
                }

                let best_channel = self
                    .channel_energy
                    .iter()
                    .enumerate()
                    .max_by(|left, right| left.1.total_cmp(right.1))
                    .map(|(channel, _)| channel)
                    .unwrap_or(0);
                let best_energy = self.channel_energy[best_channel];
                let chosen_channel = {
                    let mut selection = self
                        .microphone_channel_selection
                        .lock()
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    let previous_channel = selection
                        .selected_channel
                        .filter(|channel| *channel < channels);
                    let chosen = match previous_channel {
                        Some(previous) if best_energy <= f64::EPSILON => previous,
                        Some(previous)
                            if self.channel_energy[previous] > 0.0
                                && best_energy
                                    < self.channel_energy[previous]
                                        * MICROPHONE_CHANNEL_SWITCH_ENERGY_RATIO =>
                        {
                            previous
                        }
                        _ => best_channel,
                    };
                    selection.selected_channel = Some(chosen);
                    chosen
                };

                for frame in 0..frame_count {
                    self.mono_buffer.push(decode_wasapi_sample(
                        bytes,
                        (frame * channels + chosen_channel) * sample_bytes,
                        self.source.sample_format,
                    ));
                }
            }
        }
        Ok(())
    }

    fn resample_pending(&mut self) {
        // Meeting endpoints commonly deliver the requested 48 kHz. A unit
        // ratio always visits every sample once, with no fractional carry.
        if self.source.sample_rate == self.target_sample_rate && self.target_channels == 1 {
            self.pending_samples
                .extend(self.mono_buffer.drain(..).map(f32_to_i16));
            return;
        }
        let ratio = self.source.sample_rate as f64 / self.target_sample_rate as f64;
        while (self.next_source_index.floor() as usize) < self.mono_buffer.len() {
            let index = self.next_source_index.floor() as usize;
            let sample = f32_to_i16(self.mono_buffer[index]);
            for _ in 0..self.target_channels {
                self.pending_samples.push(sample);
            }
            self.next_source_index += ratio;
        }

        let consumed = self.next_source_index.floor() as usize;
        if consumed > 0 {
            let drain_count = consumed.min(self.mono_buffer.len());
            self.mono_buffer.drain(0..drain_count);
            self.next_source_index -= drain_count as f64;
        }
    }

    fn drain_complete_blocks_into(
        &mut self,
        payload: &mut Vec<u8>,
        mut emit: impl FnMut(&mut Vec<u8>) -> Result<(), String>,
    ) -> Result<(), String> {
        let samples_per_block = self.block_size as usize * usize::from(self.target_channels);
        let mut blocks = self.pending_samples.chunks_exact(samples_per_block);
        let complete = self.pending_samples.len() - blocks.remainder().len();
        let result = blocks.try_for_each(|samples| {
            payload.resize(samples.len() * 2, 0);
            encode_pcm_into(samples, payload);
            emit(payload)
        });
        // Move only the partial tail, once per packet. As before, a failed
        // pipe terminates capture and cannot replay a partially written batch.
        self.pending_samples.drain(..complete);
        result
    }

    fn drain_partial_block(&mut self) -> Option<Vec<u8>> {
        if self.pending_samples.is_empty() {
            return None;
        }
        let channel_count = usize::from(self.target_channels);
        let aligned_samples =
            self.pending_samples.len() - (self.pending_samples.len() % channel_count);
        if aligned_samples == 0 {
            self.pending_samples.clear();
            return None;
        }
        let mut bytes = vec![0; aligned_samples * 2];
        encode_pcm_into(&self.pending_samples[..aligned_samples], &mut bytes);
        self.pending_samples.clear();
        Some(bytes)
    }
}

#[cfg(windows)]
fn decode_wasapi_sample(bytes: &[u8], offset: usize, sample_format: WasapiSampleFormat) -> f32 {
    match sample_format {
        WasapiSampleFormat::Float32 => {
            f32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap()).clamp(-1.0, 1.0)
        }
        WasapiSampleFormat::Pcm16 => {
            let raw = i16::from_le_bytes(bytes[offset..offset + 2].try_into().unwrap());
            f32::from(raw) / f32::from(i16::MAX)
        }
        WasapiSampleFormat::Pcm32 => {
            let raw = i32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap());
            raw as f32 / i32::MAX as f32
        }
    }
}

fn f32_to_i16(sample: f32) -> i16 {
    let scaled = sample.clamp(-1.0, 1.0) * i16::MAX as f32;
    scaled.round().clamp(i16::MIN as f32, i16::MAX as f32) as i16
}

fn start_synthetic_prewarm_impl(
    request: CaptureRequest,
) -> Result<(PrewarmSession, Value), String> {
    let prewarm_id = Uuid::new_v4().simple().to_string();
    let (stop_tx, stop_rx) = mpsc::channel();
    let (ready_tx, ready_rx) = mpsc::channel();
    let worker_request = request.clone();
    let buffer = Arc::new(Mutex::new(PrewarmBuffer::new(
        requested_prebuffer_frame_count(&request),
    )));
    let worker_buffer = Arc::clone(&buffer);
    let join_handle = thread::Builder::new()
        .name("scriber-audio-synthetic-prewarm".to_string())
        .spawn(move || {
            run_synthetic_prewarm_worker(worker_request, stop_rx, worker_buffer, ready_tx)
        })
        .map_err(|err| format!("synthetic prewarm worker thread spawn failed: {err}"))?;

    // Synthetic capture is the deterministic transport harness used by installed and unit
    // tests. Do not advertise a usable prewarm session before the worker has actually observed
    // its first audio block; otherwise an immediate capture adoption can legitimately snapshot
    // an empty rolling buffer under scheduler pressure.
    match ready_rx.recv_timeout(Duration::from_secs(1)) {
        Ok(Ok(())) => {}
        Ok(Err(err)) => {
            let _ = stop_tx.send(PrewarmWorkerCommand::Stop);
            let _ = join_handle.join();
            return Err(err);
        }
        Err(err) => {
            let _ = stop_tx.send(PrewarmWorkerCommand::Stop);
            let _ = join_handle.join();
            return Err(format!(
                "synthetic prewarm did not observe its first audio block: {err}"
            ));
        }
    }

    let endpoint_selection = endpoint_selection_payload(
        &request,
        Value::Null,
        "synthetic",
        false,
        Value::String("syntheticPrewarmHasNoNativeEndpoint".to_string()),
    );
    let session = PrewarmSession {
        prewarm_id: prewarm_id.clone(),
        source: "synthetic-prewarm",
        request: request.clone(),
        control_tx: stop_tx,
        wake_event: None,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        buffer,
        block_size: request.block_size,
        native_endpoint_id_hash: Value::Null,
        endpoint_selection: endpoint_selection.clone(),
        mix_format_payload: Value::Null,
        resampler_payload: Value::Null,
        microphone_channel_selection: Arc::new(Mutex::new(
            MicrophoneChannelSelectionState::default(),
        )),
    };
    let payload = json!({
        "sidecar": SIDECAR_NAME,
        "prewarmAvailable": true,
        "syntheticPrewarm": true,
        "wasapiPrewarm": false,
        "source": "synthetic-prewarm",
        "prewarmId": prewarm_id,
        "sampleRate": request.sample_rate,
        "channels": request.channels,
        "captureChannels": request.channels,
        "sampleFormat": "pcm_i16_le",
        "nativeEndpointIdHash": Value::Null,
        "endpointSelection": endpoint_selection,
        "requestedFormat": request.to_payload(),
        "audioFrameProtocol": audio_frame_protocol_payload(),
        "prebufferFrameTarget": requested_prebuffer_frame_count(&request),
    });
    Ok((session, payload))
}

#[cfg(windows)]
fn start_wasapi_prewarm_impl(request: CaptureRequest) -> Result<(PrewarmSession, Value), String> {
    let prewarm_id = Uuid::new_v4().simple().to_string();
    let (stop_tx, stop_rx) = mpsc::channel();
    let (ready_tx, ready_rx) = mpsc::channel();
    let worker_request = request.clone();
    let buffer = Arc::new(Mutex::new(PrewarmBuffer::new(
        requested_prebuffer_frame_count(&request),
    )));
    let worker_buffer = Arc::clone(&buffer);
    let microphone_channel_selection =
        Arc::new(Mutex::new(MicrophoneChannelSelectionState::default()));
    let worker_channel_selection = Arc::clone(&microphone_channel_selection);
    let wake_event = Win32WakeEvent::new().map(Arc::new);
    let worker_wake_event = wake_event.clone();
    let join_handle = thread::Builder::new()
        .name("scriber-audio-wasapi-prewarm".to_string())
        .spawn(move || {
            run_wasapi_prewarm_worker(
                worker_request,
                stop_rx,
                worker_wake_event,
                ready_tx,
                worker_buffer,
                worker_channel_selection,
            )
        })
        .map_err(|err| format!("WASAPI prewarm worker thread spawn failed: {err}"))?;

    let ready = match ready_rx.recv_timeout(Duration::from_secs(3)) {
        Ok(Ok(ready)) => ready,
        Ok(Err(err)) => {
            let _ = stop_tx.send(PrewarmWorkerCommand::Stop);
            if let Some(wake) = wake_event.as_ref() {
                wake.signal();
            }
            let _ = join_handle.join();
            return Err(err);
        }
        Err(err) => {
            let _ = stop_tx.send(PrewarmWorkerCommand::Stop);
            if let Some(wake) = wake_event.as_ref() {
                wake.signal();
            }
            let _ = join_handle.join();
            return Err(format!("WASAPI prewarm did not become ready: {err}"));
        }
    };

    let ready_endpoint_id_hash = ready.endpoint_id_hash.clone();
    let ready_endpoint_selection = ready.endpoint_selection.clone();
    let ready_mix_format = ready.mix_format.to_payload();
    let ready_resampler = json!({
        "sourceSampleRate": ready.mix_format.sample_rate,
        "targetSampleRate": request.sample_rate,
        "sourceChannels": ready.mix_format.channels,
        "targetChannels": request.channels,
        "method": "nearest",
    });
    let session = PrewarmSession {
        prewarm_id: prewarm_id.clone(),
        source: "wasapi-prewarm",
        request: request.clone(),
        control_tx: stop_tx,
        wake_event,
        join_handle: Some(join_handle),
        started_at: Instant::now(),
        buffer,
        block_size: request.block_size,
        native_endpoint_id_hash: ready_endpoint_id_hash.clone(),
        endpoint_selection: ready_endpoint_selection.clone(),
        mix_format_payload: ready_mix_format.clone(),
        resampler_payload: ready_resampler.clone(),
        microphone_channel_selection,
    };
    let payload = json!({
        "sidecar": SIDECAR_NAME,
        "prewarmAvailable": true,
        "syntheticPrewarm": false,
        "wasapiPrewarm": true,
        "source": "wasapi-prewarm",
        "prewarmId": prewarm_id,
        "sampleRate": request.sample_rate,
        "channels": request.channels,
        "captureChannels": request.channels,
        "sampleFormat": "pcm_i16_le",
        "nativeEndpointIdHash": ready_endpoint_id_hash,
        "endpointSelection": ready_endpoint_selection,
        "requestedFormat": request.to_payload(),
        "audioFrameProtocol": audio_frame_protocol_payload(),
        "prebufferFrameTarget": requested_prebuffer_frame_count(&request),
        "mixFormat": ready_mix_format,
        "resampler": ready_resampler,
    });
    Ok((session, payload))
}
