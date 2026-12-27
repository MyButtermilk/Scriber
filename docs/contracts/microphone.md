# Microphone and device handling

- After audio admission, start buffering before the cold Pipecat import.
  Budget the input queue in audio time for the configured block size.
  Announce listening only when the audio path can actually deliver frames.
  A stop, push-to-talk release, lost claim or shutdown during import must
  end that generation's producer promptly and discard its buffered audio.
  Supervise the outstanding import separately. A routine stop after start
  must drain accepted audio through EOS, including late frames. Once input
  is sealed, provider finalization can overlap durable cleanup.
- One lease owns each warm handoff. Preserve a temporary idle deadline
  across rejected starts, and bind its callback and any delayed resume to
  that lease. An old timer must never close or suppress a successor.
  Keep native release obligations until confirmed. A release must not wait
  under the listening lock for a heartbeat callback that needs the same lock.
  See [cold capture tests](../../tests/test_live_mic_cold_capture.py) and
  [shutdown tests](../../tests/test_live_mic_shutdown.py).
- Preserve the default-device change reason when coalescing inventory events.
  Apply it only to the same running capture generation, using the latest
  inventory. A reused capture ID alone does not establish ownership.
- Bind automatic Live Mic insertion to the **foreground window and native
  focus at the accepted stop**. A toggle, push-to-talk release or click on
  the non-activating overlay captures the foreign root HWND, focused HWND,
  PID and process creation FILETIME before dispatch. The classic RDP hook
  requires mstsc on press and samples the actual foreground on release.
  A missed release has no destination, even if a later press retires it.
  Windows focus cannot identify a field inside the remote session or reliably
  distinguish web fields sharing one native control. Use the current selection
  in the verified editor. Never move the caret or reactivate a window.
- Keep the initial identity for Office preloading and emergency drains.
  A queued start carries its own identity. Only the first accepted stop
  may replace it, including with an unavailable target. A Recorder or tray
  stop supplies no external editor. Silence detection samples at the stop
  only for a session that began with a valid target. Never pick an app
  that gains focus while waiting for the transcript.
- Keep the chosen identity through ordered finalization and polishing.
  Recheck the window, process and known focus at every handoff. Only before
  the first write, allow 250 ms for the same editor to regain focus, for
  example after a closing menu. A failed match
  seals the rest of that session, even if focus later returns. Keep all words
  in the normal transcript. Never automatically copy skipped text or retry
  an uncertain insertion. Report a clipboard owner or sequence change before
  the first paste as `clipboard_changed`. Log each skip as
  `injector.insertion.skipped` with its reason and a fixed detail label,
  without text, titles or window identity. A partially delivered dictation
  still needs a warning about possible duplication. Disabled insertion and
  empty sessions stay quiet.
  See [desktop insertion](desktop-and-api.md) and
  [the simulated handoff tests](../../tests/test_dictation_target.py).
- In the default automatic mode, a [Chromium editor](../../src/runtime/windows_editor.py)
  receives text directly through its verified host. An interrupted write
  must stop even if the same window later regains focus. Keep the
  [browser cases](../../tests/test_chromium_text_insert.py) separate from the
  [real editor smoke](../../scripts/smoke_chromium_dictation.py). The per-user
  fast clipboard option described in [desktop insertion](desktop-and-api.md)
  uses a single guarded paste instead, including for embedded WebViews.
- A delete in progress or a committed deletion revokes outstanding handoffs,
  including delayed clipboard reads and queued Office insertion. For deferred
  text, allow the pipeline runner up to one second after provider stop to
  deliver its final words before taking the text snapshot. A slower runner
  must not send an incomplete draft to polishing or paste it. Release the
  next dictation and retain late words only against the original, undeleted
  entry. If the setting was turned off during capture, an otherwise complete
  deferred draft can use the same guarded raw-text handoff. Cancelling an
  ongoing polish does not imply consent to a new paste. See the
  [insertion race tests](../../tests/test_dictation_insertion_races.py).
- Keep PortAudio access guarded through the shared device guard lock.
- Start the normal transcribing or silence notification alongside capture
  shutdown. A slow WebSocket must not delay capture shutdown, polishing or
  insertion. Join the notification before reporting failure or completion.
  Keep the explicit visibility hold for manual provider replay.
- After stop, while Azure transcribes a dictation that OpenRouter will polish,
  Scriber may send one rate-limited `GET /api/v1/key` if the pool has spare
  capacity. The owner approved sending the API key here on 2026-12-23. The
  request is free; discard its response and never log it. Before stop, only the
  unauthenticated, empty OPTIONS request is allowed. Generate only after the runner has settled its final text.
  A second OpenRouter cleanup may overlap the previous dictation. Keep local
  models and direct providers serialized. Wait for the predecessor before
  handing off even a raw fallback, check the original target at delivery and
  release the next write before any fallback notification.
- Do not enumerate or refresh PortAudio devices while an active stream is being
  torn down unless the existing guarded/deferred path handles it.
- Reuse one `InputDeviceInventory` within a selection. Cache format checks
  only within that snapshot. Device indices can change after a refresh, so
  resolve the saved favorite against the next snapshot. A passive poll that
  can already identify the default host need not probe input formats.
- `DeviceMonitor` should use native Windows endpoint events where available.
  With active native events, polling is only a sparse safety net; faster polling
  is fallback-only when native events are unavailable.
- Device refresh is recording-aware and can be deferred until idle.
  Passive polling must preserve an outstanding PortAudio refresh and its
  paired prewarm resume. Repeated quiesce calls retain that resume obligation
  until the actual refresh completes, including when the old producer is
  already pending a confirmed stop and no public prewarm ID remains.
  Refresh quiescence must preserve a capture-owned prewarm handoff, including
  the interval after native adoption and before Python's first-live commit.
  Settings and watchdog disable paths preserve that same capture ownership.
  Refresh also retains starts whose native response is still pending, settles
  their cleanup within a bounded wait, and cannot override a newer refresh,
  capture, or shutdown generation.
- Explicit Always On includes webcam microphones such as Insta360 Link. Keep
  their route warm across hotkeys, watchdog recovery and capture demotion.
  With Always On off, release webcam microphones between recordings even when
  temporary post-recording prewarm is enabled. Preserve explicit cold-start
  buffering. Identify cameras from DeviceMonitor's available favorite, selected
  input and default in that order, and check the resolved PortAudio label too.
  Never change the saved preference or audio route.
- Meeting capture and the explicit device test use a separate shared-mode
  microphone client. Reserve the input before opening it, wait for an in-flight
  idle start to settle and require a confirmed stop of any idle producer.
  Refuse the new capture if release remains uncertain.
  A running Always On webcam client is the exception: keep it open through
  the whole Meeting, including pause, Settings updates and device refreshes.
  Closing or opening that microphone while Teams uses the camera on the same
  USB device can crash the camera. Meeting capture shares the stream, or uses
  another microphone without touching the webcam. Afterwards, keep the client
  only if its endpoint still matches. Turning Always On off still releases it.
  Delayed idle resumes,
  device refreshes and Settings changes must respect the reservation through
  pause and reconnect. Resume the configured idle policy only after the
  Meeting owner releases capture. The device list itself must stay passive.
  Check camera and audio continuity in the conference client on real hardware.
- Persisted `SCRIBER_MIC_ALWAYS_ON=1` prewarm starts only after DeviceMonitor's
  initial PortAudio refresh callback has completed. Startup keeps a bounded
  fallback when initial device discovery cannot finish; do not reintroduce a
  prewarm/refresh race that leaves the Windows microphone indicator off until
  first recording. Preserve normal hotplug callback ordering so restored
  favorite-device selection is applied before idle prewarm resumes.
- Physical microphone matrix evidence is native-event-first. Use
  `-RequireDeviceRefreshEvidence` for physical Rust/WASAPI verification so artifacts prove
  native events, sparse safety polling, and zero forced per-poll refreshes.
  `-ForceRefreshEachPoll` is legacy diagnostic fallback only. The aggregate
  readiness runner can produce the guided matrix with
  `-RunMicrophoneHardwareMatrix`; when native refresh evidence is required it
  must reject forced per-poll refreshes.
- Native endpoint IDs must stay private. Use hashed native endpoint IDs in
  diagnostics and prototype mapping; do not expose raw IMMDevice IDs as public
  microphone IDs or log fields.
- Meeting device selection may expose native capture/render inventory only via
  token-protected payloads containing friendly labels and hashed IDs. Never
  expose raw capture or render IMMDevice endpoint IDs.
- Rust/WASAPI is the default and only live microphone capture path. The old
  Python `sounddevice` capture and Python idle-prewarm path have been removed;
  `sounddevice` may still be used for device listing and PortAudio-to-native
  endpoint mapping until those helper surfaces are fully native.
- `SCRIBER_AUDIO_ENGINE` is retained only as a backwards-compatible diagnostic
  input; it no longer selects Python capture. `SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE=1`
  may run the sidecar's synthetic frame-pipe transport harness for tests only.
  It remains silent unless test-only `SCRIBER_RUST_AUDIO_SYNTHETIC_SIGNAL=1` is
  also set; that mode emits deterministic system render, delayed microphone
  echo, and independent near-end speech-like tones so the installed Meeting
  device-test path can prove nonzero microphone/system/AEC-clean levels without
  user audio.
  Normal WASAPI capture/prewarm is available without
  `SCRIBER_RUST_AUDIO_WASAPI_CAPTURE=1`; `SCRIBER_RUST_AUDIO_DISABLE_WASAPI_CAPTURE=1`
  exists for tests that need the unavailable path. Within a single sidecar
  session, `captureStart` may adopt a matching `prewarmId` and write those
  buffered frames before live audio. With `SCRIBER_MIC_ALWAYS_ON=1`, the backend
  uses a Rust prewarm manager that keeps `audioPrewarmStart` alive while idle
  and passes its `prewarmId` to the next Rust capture. The
  Rust prewarm watchdog must verify live sidecar state with `audioPrewarmStatus`;
  a cached `prewarmId` alone is not proof that the microphone stream is still
  active. A running worker is not proof of audio progress either: cumulative
  frame counts and last-frame age are independent of retained prebuffer size
  and include silent PCM. After the bounded startup/freshness grace, a stalled
  worker must be stopped with native confirmation before replacement. Fence
  status results and recovery by the current route generation and capture
  ownership so a concurrent hotkey cannot lose its producer.
  A successful stop RPC alone is not confirmation: Python requires the boolean
  `payload.stopped`. Native retries must preserve a bounded completion receipt
  for that exact prewarm ID after a lost response. An unknown ID is not a stop
  receipt; retain an unconfirmed retiring process and block new microphone
  producers until its release is proven.
  Status diagnostics must keep prewarm IDs redacted and preserve
  response time, active/inactive reason, buffered-frame counters, and restart
  counts. When the stream is already warm on resume after in-place demotion,
  close the attempt with zero restart gap and no detach-to-ready measurement.
  A later device refresh must never inherit this timer.
  The prewarm diagnostics also expose a bounded redacted `recentEvents`
  timeline for start/stop/adoption/watchdog restarts so short Windows
  privacy-indicator dropouts are visible in support bundles without increasing
  steady-state log volume. Rust app-prewarm verification must include
  `recentEvents` lifecycle markers for pre-adoption start and post-resume
  adoption/resume/restart, not only a final healthy status snapshot. Always-on
  handoff is latency- and privacy-indicator-sensitive: when WASAPI capture
  adopts any prewarm session, including one whose initial rolling snapshot is
  empty, do not stop the idle `PrewarmSession` in the parent `captureStart`
  handler. `begin_handoff` atomically drains the rolling snapshot and redirects
  later blocks into a bounded tail; overflow must fail capture visibly. Before
  writing any adopted block, capture start must resolve the currently requested
  endpoint on a separate, single-flight COM worker while the prewarm audio worker keeps
  draining, then compare its actual endpoint hash with the endpoint already
  opened so a Windows default-device change cannot mix microphone A and B. When
  capture kind, sample format, block size, and actual endpoint still match,
  promote that same running `IAudioClient` in place:
  attach the new frame pipe, keep later blocks in the bounded handoff tail until
  the pipe connects, drain snapshot plus tail exactly once as PREBUFFER, then
  write live frames from the same client without stopping or activating another
  client. Promotion ownership uses one atomic
  `PENDING -> ACCEPTED/CANCELLED` transition before `begin_handoff`: a timeout
  that wins cancellation may use the existing overlap/snapshot fallback, while
  an accepted promotion must never silently start a second capture. The frame
  pipe handle remains RAII-owned across the command queue, nonblocking writes
  retry partial/zero/transient results only inside fixed deadlines, and the
  promoted stop path must neither call unbounded `FlushFileBuffers` nor wait
  indefinitely for its worker. The promoted `CaptureSession` owns the original
  prewarm worker so response-delivery/ACK rollback and `captureStop` both request
  stop and join only within the bounded cleanup window. A confirmed format or
  endpoint incompatibility starts the replacement client while the old client
  remains active, then stops the old client without replaying incompatible
  audio. Transient preflight or pipe-setup failures reuse the existing bounded
  snapshot/tail overlap fallback instead of first stopping prewarm. A timed-out
  resolver keeps the single-flight lease until its detached worker really exits,
  so repeated capture starts cannot accumulate COM threads. The overlap fallback
  must bound its old-worker join, finalize the tail only after that worker exited,
  fail closed on timeout, and close its frame pipe without `FlushFileBuffers`.
  Python must likewise
  keep adoption provisional until its frame reader has successfully processed
  the first non-prebuffer live frame. Live Mic requests a prebuffer only when
  passing a prewarm ID. On a fresh stream the first block is already live.
  Prebuffer frames remain durable and are
  delivered downstream, but they must not fire `on_ready` or commit the prewarm
  handoff by themselves. Early failures must
  stop the deferred session with explicit reasons such as `captureStartFailed`
  or `captureWriterFinishedBeforePrewarmHandoff`. This keeps
  `SCRIBER_MIC_ALWAYS_ON=1` optimized for minimum hotkey latency and prevents a
  visible Windows microphone privacy-indicator off/on blink between idle
  prewarm and live capture. Resolve the PortAudio/native capture route once
  when idle prewarm starts and bind it to that exact prewarm ID plus the current
  microphone/favorite configuration. A warm hotkey may reuse this immutable
  requested route and must not repeat endpoint inventory or PortAudio
  compatibility probes; Rust's actual opened-endpoint comparison remains the
  fail-closed authority. Native device events and microphone/favorite Settings
  changes must invalidate the resolution cache and rebuild idle prewarm before
  the next hotkey. Favorite restoration during device refresh must also rebuild
  a prewarm start whose native response is still in flight. Invalidate its
  generation and settle its cleanup before publishing the current route; an
  unconfirmed native stop retains ownership and blocks replacement. Never
  weaken the exact route/configuration match at adoption to hide stale metadata.
  A capture without a valid leased route keeps the normal
  fresh-resolution path. The reverse stop handoff is equally overlap-first:
  a replacement prewarm must successfully call `IAudioClient.Start()` and
  report ready before Tauri drains the active capture sidecar. A failed prewarm
  start leaves capture running until normal cleanup; never close capture first
  and reopen idle prewarm afterwards. This ordering also applies to segmented
  STT providers: resume idle prewarm before stopping physical capture, then let
  provider finalization continue independently. Before Tauri starts that
  replacement, Python must mark the active frame pipe as a pending external
  handoff; confirm it only when prewarm start succeeds, and restore normal
  `pipeClosed` failure classification when it fails. This prevents the expected
  old-sidecar EOF from polluting mid-session failure diagnostics. A
  `SegmentedSTTRecordingGate` alone does not prove that a provider can finalize
  before EndFrame. Only a real `SegmentedSTTService` or a provider with the
  explicit `vad_flush_before_end` stop capability may enter pre-EndFrame
  finalization; realtime OpenAI, Deepgram, and ElevenLabs use the latter path.
  Completion is event-driven with no fixed settle sleep: capture the final
  generation before issuing the commit, and do not let a stale earlier final
  satisfy the last commit. OpenAI, ElevenLabs and Deepgram count one answer per
  commit, and that answer ends the wait at once. A newer final without an answer
  ends it only 0.5 seconds after the commit, because it can belong to an earlier
  phrase. An answer
  without new text (silence, or Deepgram's empty reply to a Finalize after its
  endpointing already finalized the words) also completes the wait instead of
  failing the recording. Count answers right before the commit is issued.
  A real `SegmentedSTTService` completes synchronously inside its awaited flush;
  only asynchronous VAD-commit providers use the short failure deadline.
  Terminal-buffered
  services such as Azure MAI, and Gladia's bounded custom EndFrame stop, must go
  directly through EndFrame finalization instead of entering the VAD-commit
  wait. Each Live Mic start must log both the persisted
  Silero setting and the actual analyzer attachment state so support logs can
  distinguish a synthetic protocol boundary from local VAD execution. When
  the first explicit Live Mic start
  encounters the lazily unloaded Pipecat runtime, first confirm a temporary
  Rust prewarm, then import Pipecat off the aiohttp event loop; do not submit
  both to the same executor concurrently because a one-worker executor can run
  the heavy import
  first. The prewarm retains up to six seconds of post-hotkey audio. A device
  refresh or settings sync must not stop it before the recording adopts it. This
  capture-first buffer is never started before provider validation and explicit
  user intent; construction failure/cancellation must retain it only under the
  normal bounded post-recording prewarm policy. Live Mic start owns an explicit
  generation: a second toggle, explicit stop, or shutdown cancels that exact
  generation after ownership-changing waits finish, releases the persistent
  audio claim, and prevents late provider activation. A prewarm ID is valid for
  one capture start, so a watchdog restart opens a fresh stream. The prewarm
  WASAPI buffer must be larger than the idle drain interval. Recheck cancellation
  immediately after acquiring the claim, before starting the cold prebuffer
  or importing the pipeline. The Rust prewarm path is the app
  default. When no
  favorite/non-default mic is selected, keep the request as
  `devicePreference=default` with no `nativeEndpointIdHash`; the Rust sidecar
  must open the Windows default WASAPI capture endpoint directly so the visible
  microphone privacy indicator matches the active device. For selected or
  favorite microphones, the backend should prefer the private Tauri
  `audioEndpointInventory` shell IPC response for native endpoint inventory and
  use Python/PyCAW inventory only as fallback. That fallback must keep only
  active capture endpoints; PyCAW may omit flow metadata and enumerate stale
  render endpoints, so infer the local MMDevice flow from its private ID before
  hashing and never expose or return that raw ID. Active capture, prewarm, and
  passive Rust probe selection should all use the same Rust/Tauri endpoint hash
  when available. Non-default Rust capture without a native endpoint hash must
  fail before first frame; it must not silently use the Windows default endpoint
  or attach default-device metadata to a resolved favorite.
- Explicit Live Mic capture and cold-start prebuffer requests each have a
  six-second shell IPC budget. This covers the five-second sidecar response
  deadline plus dispatch and acknowledgement. Idle prewarm keeps its two-second
  budget.
  A start that misses it is closed by the shell. The watchdog then retries
  after 3, 6, 12, 24 and 48 seconds, and otherwise checks an idle stream once a
  minute. The shell waits up to ten seconds for Live Mic start/toggle HTTP
  responses to allow for cold runtime loading. Never retry a sent toggle or
  start command on timeout. On cancellation, settle native ownership and close
  a late stream before releasing its lease. The three-second first-live-frame
  deadline starts separately after capture opens. Keep device selection,
  capture-start IPC and first live frame timings separate. Within the IPC
  total, `captureStartQueueMs` measures waiting for Python's audio command
  lock. `captureStartTransportMs` covers the named-pipe exchange with Tauri,
  including native startup. A queue timeout has no transport measurement.
- The Rust audio frame-pipe protocol is length-prefixed and versioned. Keep the
  Rust and Python header fixtures in sync when changing it.
- A successful Rust capture stop ends with exactly one ordered, zero-payload
  `AUDIO_FRAME_FLAG_END_OF_STREAM` control frame after every remaining PCM
  block. Python validates that frame, waits for it after an acknowledged
  sidecar stop, and reports missing EOS as a mid-session failure; pipe EOF or a
  stop response alone is not proof that the last captured audio reached Python.
  Keep Python audio acceptance open through that EOS and drain the downstream
  audio queue before final provider shutdown. The sidecar may finalize an
  optional preparation worker only after EOS and must retain ordered QPC
  markers for last audio, capture stop, and encoder-tail start/completion.
- Frame-pipe client connection waits must have a hard deadline. Live and
  synthetic capture pipes remain nonblocking after connection so a stalled
  Python reader cannot block the audio writer; Meeting relay output pipes may
  switch to blocking mode only after their bounded connection succeeds.
- Rust frame-pipe PCM is read into Python for downstream Pipecat/provider
  processing. If capture fails before the first frame, the recording fails
  visibly; do not reintroduce a Python capture fallback.
- Optional capture-time preparation receives shared PCM segments only after the
  authoritative frame-pipe write succeeds. Its bounded nonblocking queue may
  invalidate and discard only the derived candidate on overflow, worker loss,
  size overflow, or capture failure; it must never block capture or drop the
  authoritative PCM stream. A production artifact may cross processes only
  through the shell-created `wav_pcm16_file_v1` lease. Tauri validates the
  exact path, lease ID, size, and RIFF/data lengths before ownership transfers;
  Python validates the WAV again before opening it and releases the opaque
  lease after upload. Never accept a caller-supplied artifact path or unlink a
  leased file directly from Python. `wav_pcm16_file_v1` is production-capable
  but remains an explicit Speechmatics opt-in after the installed A/B decision.
- Preserve Rust audio stop-health diagnostics across all layers: sidecar stop
  reason, writer connection state, frames/bytes written, writer error, uptime,
  PID, exit status, reader-thread liveness, prewarm session counters, and
  restart counts must stay available in nested active-capture or prewarm
  diagnostics.
- `SCRIBER_MIC_ALWAYS_ON` is implemented as idle prewarm plus bounded rolling
  prebuffer. Do not reuse Pipecat session state across recordings.
- `MicrophoneInput` still queues raw callback frames; only visualizer/input RMS
  work is throttled to about 60 Hz.
- Native WASAPI microphone-array downmixing selects the strongest RMS source
  channel with hysteresis instead of averaging all channels, because anti-phase
  array channels can cancel audible speech. Preserve that selection across an
  Always-On-Mic prewarm adoption. System loopback remains an all-channel
  average; do not apply microphone selection semantics to rendered audio.
- The Tauri shell may keep at most one idle `scriber-audio-sidecar --stdio`
  standby worker spawned in the background without issuing any audio, COM, or
  WASAPI command so microphone, camera, and headset privacy lights stay off.
  Claiming the standby worker for `captureStart`, `prewarmStart`, or
  `meetingCaptureStart` must verify the executable path and process liveness,
  reset session uptime, retry at most once with a fresh process only on a
  pre-response pipe failure or EOF, and schedule background replenishment after
  use. Shell quit, exit, restart, backend replacement, and desktop update
  installation must shut down any idle standby worker and fence concurrent
  refills by lifecycle epoch and update suspension; `SCRIBER_AUDIO_SIDECAR_STANDBY=0`
  disables the standby slot.
