# Providers and media

## YouTube session handling

YouTube sign-in recovery works without an add-on: `src.youtube_login` owns an
explicitly requested, temporary Chrome/Edge instance with a fresh profile and a
private context disposed on debugger disconnect. Never attach to existing
profiles, inspect login fields, or read cookies for any URL except YouTube.
Join launch/cleanup across cancellation; close only that owned instance. A
session revision prevents late sign-in from overriding a newer clear/import.
The extension uses `activeTab` for the ordinary video handoff. Session transfer
requests the optional `cookies` permission and host access limited to
`https://*.youtube.com/*` and `http://127.0.0.1:8765/*`. Each video handoff or
app-initiated browser connect (`POST /api/youtube/session/browser-connect`)
offers a one-use RAM capability; the authenticated app must match the pending
video or one-use connect correlation ID before the extension uploads.
Keep this narrow extension-origin loopback lane separate from general API
CORS/token authentication. Never put cookies or capabilities into deep links,
logs, job persistence, files, or status responses. Filter domains before
transmission and again in `src.youtube_session`; private HTTPS extractor jars
expire after two hours. Private-window sign-in and manual cookies.txt import
remain available as fallbacks without an add-on.
The recovery UI links to the official Store ID `ilbdnbhdihacgkaedacmndeabbiondob`.
Verify the published version before describing Store availability.
Cookie permission must never gate the in-page video deep link. Session uploads
accept only the official Store extension origin, require a non-empty account
cookie, and compare the revision captured at app acceptance; manual import and
disconnect revoke pending offers. Visitor cookies must not replace a sign-in or
invalidate a private login. Bind automatic retries to both attempt and transcript
identity. Queue observed video handoffs through acceptance and job creation.
Distinguish browser/protocol timeouts from the five-minute sign-in timeout.
`backend_runtime.yt_dlp_compat` corrects the pinned TV identity (`#17723`),
uses the `tv` default `player_js_variant` (`#18124`) and authenticated TV-first
client order (`#18051`), enables Windows native `truststore` TLS verification
for yt-dlp HTTPS requests, and disables unneeded EJS player-cache output
without relaxing the hardened wrapper bounds. Caption extraction sets
`ignore_no_formats_error: True` so available subtitles are never discarded when
media format selection yields no playable streams.
Caption lookup keeps the same YouTube clients but leaves the media URLs undecoded
(`skip_media_url_challenges`). An audio download runs QuickJS only if an audio
track exists solely behind a protected URL (`skip_challenges_beside_open_audio`).
Its retries always decode everything.
Validate accepted authentication with a real download before reporting sign-in recovery.

## Provider requests and media processing

- Resolve Speechmatics language at admission. Use an explicit selection
  first, then a valid configured `SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE`.
  Enhanced Batch accepts `auto` when neither is set. Streaming with
  `linden-1` requires a fixed language and must return
  `speechmatics_language_required` before opening the microphone if missing.
  Preserve language packs and the frozen choice across retries. Never change
  providers or upload a second time to discover the language.

- Batch audio capabilities are keyed by exact provider, route, and model family
  in `src/core/provider_audio_formats.py`; batch and realtime capabilities are
  separate. A generic OGG or WebM container claim never proves Opus support,
  and capability lookup for unknown models, inactive routes, or declared custom
  endpoints fails closed. Preserve the registry revision, verification date,
  evidence reference, exact container+codec format, upload bound, and explicit
  direct-pass-through allowlist.
- File-backed direct STT probes both container and codec before selecting
  provider input. New batch encodes prefer mono 64-kbit/s MP3 when the exact
  route accepts it; convert lossless inputs instead of uploading large WAVs.
  Recognize Float32 PCM WAV as decodable source audio, then normalize it to the
  route's verified upload representation; recognition is not provider
  pass-through capability. Verify the generated container and codec strictly.
  Preserve allowed lossy originals byte-for-byte, including MP3 and verified
  Opus/AAC, to avoid increasing size or adding another lossy encode. Azure MAI
  and OpenRouter retain their narrower MP3-only original policy. Meta Voice
  remains WAV-only. Generate only implemented, verified representations.
  `prepare_provider_wav_stream` applies this same policy to buffered final-only
  cloud processors and owns their temporary upload files, without closing the
  borrowed capture spool. A dictation through these processors encodes the same
  MP3 while the user speaks: `mp3_capture_args` must keep writing the bytes that
  `mp3_transcode_args` writes after stop. Only its ID3 and MPEG Layer III header
  is checked, without FFprobe. When that candidate is missing, failed or not an
  MP3, prepare the WAV spool after stop as before, still ahead of the first
  provider request. Speechmatics public SaaS MP3 support was verified
  against its current Batch Input documentation on 2026-09-27; injected replay
  transports and custom endpoints retain their exact WAV contract. Soniox's
  existing buffered 32-kbit/s Opus path, segmented Pipecat requests, native
  realtime PCM, and local inference are unchanged. Smaller requests do not
  establish lower end-to-end latency: encoding and provider decoding also cost
  time. Generated provider artifacts are task-scoped, size-checked, and
  deleted when their async context exits. File/YouTube jobs persist the frozen
  provider route, exact format, capability id/revision, selection mode, and
  implementation before the provider request; recovery must not switch any of
  those fields silently.
- Long-file limits are specific to the active endpoint. OpenRouter MAI 2.5
  admits 18,746,928 bytes of MP3 per part within a 25,000,000-byte JSON request.
  Frozen MAI 2 multipart requests admit 25,000,000 MP3 bytes. Both models have
  a two-hour duration bound per part. Azure Speech REST `2025-10-15` is below 250 MB and two
  hours per request. Soniox async documents 300 minutes, but no numerical
  per-file byte ceiling; its 10-GB stored-file quota is not an upload limit.
  Keep local ingestion bounds distinct from these provider limits. See the
  dated official-source table in `docs/ARCHITECTURE.md` before changing them.
  File selection follows `src/api/upload_policy.py` and checks the raw audio
  limit only for audio inputs. Show individual rejections in mixed batches.
  Every upload must release its queue slot, including malformed responses.
  A successful admission requires a nonempty transcript ID.
- Measure the full MP3 duration for admission, preparation and splitting.
  `src/runtime/mp3_frames.py` counts MPEG audio frames through the end of
  the stream. Bitrate estimates and final packet timestamps can miss speech.
  If the sample rate changes or the frame layout is uncertain, count decoded
  PCM samples to the end of the file. Run these checks off the event loop.
  The format probe must also decode audio at the start of the file.
- Preparation can reuse a verified MP3 probe within one request. Hash the
  bytes before and after the probe and check the same SHA-256 when planning
  and reopening the file. A generated file needs its own verification.
  Keep this temporary check separate from the durable source hash and frozen
  request. On cancellation, wait for the worker to release temporary files
  before deleting them.
- Preserve fitting files intact. When splitting, keep a versioned manifest
  on the source timeline. Prefer pauses and use local frame sizes for
  variable-bitrate audio. Upload windows may overlap briefly, but their core
  intervals must cover the whole recording exactly once. If a window already
  contains the last packet, assign it the tail without another request.
  Before HTTP, confirm that each copy starts with decodable audio and fits
  the byte and duration limits.
  Merge by monotone timestamp-and-text evidence, never global string dedup or
  an LLM rewrite. Preserve uncertain text and project boundary warnings outside
  transcript speech. Scope provider speaker IDs to each request until overlap
  evidence supports a mapping.
- File-job part checkpoints bind the exact source hash, frozen route, request
  shape, and manifest. Validate and commit each received result before
  cancellable response/request cleanup or starting the next part. Explicit
  resume reuses paid results and must refuse ambiguous in-flight
  requests; never clear a no-replay fence merely because a partial result
  exists. Retain owned source audio while resume requires it, and delete the
  checkpoints with transcript deletion. Soniox can resume known remote IDs
  through polling; a lost create response is not an idempotent request.
  Once a provider has accepted a job, `get_accepted_job` repeats its status
  and result GETs after a connection error, timeout, cut body, HTTP 429 or
  500/502/503/504, within the job's existing poll deadline. Honor
  `Retry-After`. Never repeat an upload or create request this way. Other
  statuses and reported job failures are final.
  For checkpointed OpenRouter uploads, release only the exact part of the
  current attempt when the HTTP client reports an initial connection failure
  or connect timeout, one transport attempt, zero bytes written and no response.
  A redirect, missing telemetry or lost response leaves the part protected.
  If an older duration estimate was wrong, a confirmed response for the
  entire original MP3 can still be valid. Match the saved route, request,
  limits and manifest. Recheck the original path, size and SHA-256 before
  reusing the validated response. Keep the saved manifest unchanged. This
  exception never permits another upload or applies to generated files or
  multipart plans.
- Caption-first YouTube jobs persist the audio STT route only as
  `plannedFallbackRoute`. They select one actual `executionRoute` after caption
  resolution, and `executedRoute` must later match that selection. A successful
  caption run must never be reported as if the planned billable audio fallback
  executed. When a YouTube audio checkpoint exists, continue from that
  audio and skip any new caption lookup, even if captions are now available.
- File and YouTube progress belongs to the current in-memory attempt. Keep
  status, summary ownership, cancellation, retry and paid-call fences authoritative.
  Drop late callbacks after an attempt changes. A phase with no measurement has
  no percentage or countdown. Report yt-dlp byte measurements at most four
  times a second and omit an unverified total. For multipart STT, count a part
  only after validation and any required durable checkpoint. Use elapsed time
  for newly transcribed parts and their non-overlapping audio durations to
  estimate remaining provider time. Reused parts count toward completion but
  contribute no timing samples. Never poll a provider or persist an additional
  checkpoint for progress. See [the transport contract](desktop-and-api.md#rest-and-websocket-contracts).
- A separate estimate to canonical transcript completion excludes any summary.
  On first attempts only, a read-only worker reads the latest 64 attempts
  before indexed joins. It skips busy databases and discards results after
  250 ms. It selects successful first File attempts from the past 30 days
  with matching frozen provider, model, transport, language, response, timing,
  diarization and request options. A File attempt spans the provider and local
  finalization after input preparation. YouTube attempts include download time
  and cannot supply samples.
  Either workflow may use comparable File timings once its audio is ready.
  Scale timings for recordings within 20% of the current duration. Require
  at least three samples and at least 75% of candidates within 25% of the
  median, then use the median of those inliers. Missing, stale, inconsistent
  or unavailable evidence leaves this estimate absent. This lookup reads no
  transcript text, filenames or source URLs and creates no new durable data.
- Direct aiohttp provider calls created by the production controller share one
  `ProviderHttpTransport` on the owning asyncio event loop. Keep its bounded
  Happy-Eyeballs/DNS/connection pool and close it during backend shutdown.
  Live Mic recording prewarms and renews unauthenticated empty `OPTIONS`
  sockets for all HTTP STT upload routes (including regional Soniox async,
  Mistral, AssemblyAI, Gemini STT, Gladia async, Smallest async, Modulate
  async, Meta async, and configured Speechmatics batch endpoints) and cloud
  post-processing routes (including Meta and OpenAI's loop-bound shared
  `DefaultAsyncHttpxClient`, which keeps idle sockets for 120 s instead of
  the SDK's five and also closes during backend shutdown).
  Diagnostics may retain only a bounded provider label, opaque flow id, hashed
  origin, connection/DNS outcome, chunk counts, and timings; never URL paths,
  queries, headers, filenames, request bodies, or transcripts. Once
  `request_started` makes remote acceptance ambiguous, or a provider result was
  received but its durable provider-stage write cannot be confirmed, automatic
  job retry is disabled so billable work is not replayed. A durable recovered
  provider StageResult remains the only safe way to continue without a second
  provider call.
- Standard backend builds pin `pipecat-ai[silero]==1.14.0`. Regenerate both
  constraint files with a Windows/CPython 3.15.3 resolution and keep them
  identical apart from their headers. Pipecat 1.8+ connects services inside
  `setup()` and holds frames until `StartFrame`; tests that drive a real
  service connection must patch the connector before `setup()` or drive
  `_connect_websocket()` directly so no provider traffic leaves the test.
  Azure MAI and local ONNX explicitly use Pipecat's `DEFAULT_TTFS_P99` for
  speech-end metadata when no measured latency is supplied. Capture timing
  and provider timeouts stay unchanged. Preserve explicit ONNX overrides.
  Provider factories must use the Pipecat `Settings` API. Do not restore deprecated
  `InputParams`, `LiveOptions`, or pre-1.5 fallback paths. Overrides of
  `push_error` must forward Pipecat 1.14's `category` and
  `force_treat_as_permanent` keywords. Every Scriber `PipelineWorker` passes
  `idle_timeout_secs=None`: Pipecat otherwise cancels a worker after 300 s
  without transcription or VAD speech frames, which discards a long
  whole-recording dictation and truncates a file with a long quiet passage.
  The Pipecat file path routes every provider `ErrorFrame` to the worker's
  `on_pipeline_error` handler, including downstream errors through
  `_FileProviderErrorProcessor`. Cancel unfinished input immediately rather
  than waiting for EOF, and never report a pipeline that ended before its
  `EndFrame` as a complete transcript. A file has no local VAD, so services
  that transcribe only audio a VAD stop closes get boundaries from
  `_FileCommitSegmenter`: OpenAI, ElevenLabs and segmented uploads such as
  Groq every 20-30 s at a pause, Deepgram one Finalize after the last audio. Before `EndFrame` the file path
  waits, idle-bounded, for one provider result per commit. Pipecat queues a
  worker cancellation behind the EndFrame it waits for without a bound, and a
  processor that raises on that EndFrame never forwards it. Error, abort and
  stop-timeout paths therefore use `_cancel_worker_past_end_frame`, which also
  sends a CancelFrame into the pipeline itself; never await the runner task
  where a caller's cancellation could reach it, and bound abort waits.
  Synthetic VAD turn
  boundaries must use `VADUserStartedSpeakingFrame` and
  `VADUserStoppedSpeakingFrame`, which are the frames consumed by Pipecat
  streaming and segmented STT services. The frozen runtime import gate must
  reject a sidecar containing any other Pipecat version. Every direct
  `pipecat.*` import under `src` must also appear as that exact module in the
  frozen runtime contract; the AST parity gate prevents a nearby bundled module
  from masking a missing import such as `pipecat.transports.base_input`. Custom
  STT services must initialize complete `STTSettings` with at least `model` and `language`,
  and must consume `STTUpdateSettingsFrame.delta`; do not restore legacy
  `frame.settings` dictionaries or constructors that leave Pipecat settings as
  `NOT_GIVEN`.
- `BufferedWavProcessor` owns its PCM spool and closes only sessions that
  it creates. Reserve header space before rollover. Finish disk-backed header
  writes before releasing the spool. A normal stop publishes at most one
  final result. Cancellation discards PCM and releases adopted WAV artifacts
  without encoding, uploading, or emitting final text. Recording gates discard
  active boundaries on `CancelFrame`, including later cleanup flushes;
  `EndFrame` and `StopFrame` retain their normal finalization behavior.
- Do not add Pipecat's `local-smart-turn` extra to the standard sidecar: in
  Pipecat 1.14 it pulls Torch, Torchaudio, and Transformers. SmartTurn remains
  optional; import `LocalSmartTurnAnalyzerV3` directly and do not couple it to
  the removed `pipecat.processors.user_idle_processor` module. Pipecat
  `TransportParams` does not own VAD or turn analyzers: eligible segmented and
  async live pipelines must wire an explicit `VADProcessor`. Native realtime
  providers, including Soniox, do not attach local SmartTurn. Analyzer instances
  are session-owned; a startup-warmed
  instance may be claimed once but must never return to a global cache after
  processor cleanup. When model prewarming is enabled, replenish empty warmup
  slots in the background only after the prior pipeline and capture have torn
  down, using newly constructed instances. The standard
  recording path uses bundled Silero VAD and ONNX runtimes without those
  heavyweight dependencies.
- Meeting Smart Turn is an optional microphone-preview boundary refinement. It
  may merge provider-final tokens while the local analyzer reports an
  incomplete phrase, but must not gate durable audio, system-audio preview, or
  canonical finalization. Failure must fall back to provider endpointing.
- Meeting transcription mode is a persisted per-meeting contract with exactly
  `live_final` and `final_only`. Settings owns the choice; the Meeting start and
  import surfaces may summarize it but must not expose a second provider/model
  selector. `final_only` must skip every live-preview start/restart path while
  preserving native capture, 30-second checkpoints, final transcription,
  diarization, analysis, and recovery. Imports are always `final_only`.
- Provider-cost copy is an estimate, not billing authority. Captured Meetings
  assume separate microphone and system tracks; imported Meeting audio assumes
  one track. Add provider diarization cost only to the system/import track on
  which it is requested, and keep pricing sources plus the checked date visible.
- Soniox Async defaults to `stt-async-v6` (`stt-async-v5` is deprecated and
  sunsetting on 2026-12-15). Keep `SCRIBER_SONIOX_ASYNC_MODEL` as an override
  for temporary compatibility, but do not restore `stt-async-v4` or
  `stt-async-v5` as the code default. Direct Soniox async upload
  prefers WebM/Opus, which the provider accepts; WAV is only a local encoding
  fallback when bundled ffmpeg cannot produce WebM. Stream spooled PCM into
  the encoder and drain its output concurrently. Once upload starts, never
  change formats and retry in response to a provider rejection. A dictation
  feeds the same FFmpeg command while the user speaks and encodes the PCM spool
  after stop only when that candidate failed.
- Live Mic can return text while `src/runtime/remote_cleanup.py` supervises
  best-effort deletes for Soniox, Gemini, Speechmatics, Gladia and AssemblyAI.
  Wait for cleanup in File jobs, when the recording owns the session or
  when the supervisor has stopped accepting tasks. For Gemini, Speechmatics,
  Gladia and AssemblyAI, record the file or job ID before leaving the creation
  response so cancellation still triggers cleanup. Hold the shared HTTP
  session from upload through handoff. At pool shutdown, late deletes share
  one second to finish and 250 ms to cancel.
  A DELETE must never change the transcription's request status.
- Soniox realtime authenticates every WebSocket upgrade (including reconnects)
  with `Authorization: Bearer`; start messages must not contain `api_key`.
  `src/soniox_realtime.py` adapts pinned Pipecat 1.14 connection setup and
  error frames (including authentication errors without tokens);
  preserve its inherited parser and lifecycle and the `SonioxSTTService` name
  used by manual-stop/cleanup. It opens the socket through Pipecat's
  `_websocket_connect` so the two-second closing handshake and bounded sends
  apply. Keep transport wire logging disabled so DEBUG
  cannot expose credentials. The shared transport boundary strips raw exception
  and close-reason text while retaining normal/error closure classes and codes.
  Installed replay enforces the same handshake.
- Soniox realtime live transcription defaults to `stt-rt-v6` (`stt-rt-v5` is
  deprecated and sunsetting on 2026-12-15). Keep `SCRIBER_SONIOX_RT_MODEL` as
  an override for temporary compatibility, but do not restore `stt-rt-v4` or
  `stt-rt-v5` as the code default.
- Soniox data residency defaults to `SCRIBER_SONIOX_REGION=us`. Settings may
  select only `us` or `eu`; persist the choice independently of the API key.
  Every Soniox boundary in one session must resolve from that same choice:
  Pipecat realtime, dual-stream Meeting preview, buffered async, and direct
  file/YouTube/Meeting finalization. EU uses `api.eu.soniox.com` and
  `stt-rt.eu.soniox.com`; US uses the unqualified Soniox domains. Never infer a
  region from an API key, silently fail over across regions, or log credentials.
  The API-key popup must explain that Soniox first enables regional deployment
  for the organization and that the user must create an EU project and use its
  region-specific key; keep the official docs and `support@soniox.com` links.
- Meeting Soniox realtime uses two independent supervised streams. Provider
  preview is best-effort: start Native Capture plus the durable recorder before
  connecting live STT on initial start, every resume, and default-device
  recovery. Missing credentials, provider initialization failures, and later
  disconnects must leave capture in `recording` with a visible degraded preview,
  not fail or backpressure the recorder. Retain bounded preview queues, one
  `live_stt_reconnect` gap per outage, bounded exponential reconnect (an outage
  ends only with the first valid provider message, not with an open socket),
  shared-timeline timestamp rebasing, and versioned `meeting_live_status`
  reconnect/recovery/degraded events. Report the first preview-queue overflow
  immediately; durable recorder loss must remain zero. Meeting realtime
  requests Soniox speaker diarization for both the system-audio and microphone
  streams because multiple in-room participants may share one microphone. The
  first realtime microphone speaker remains `You`; additional detected speakers
  retain anonymous labels. Preserve every contiguous speaker-token run as its
  own timestamped final live segment, normalize raw provider speaker ids by
  first appearance, and scope raw ids to one WebSocket connection so reconnect
  reuse cannot silently merge people. Final batch transcription requests native
  or local speaker separation independently for both canonical tracks; collapse
  the microphone result to `You` only when it contains exactly one speaker.
- Live microphone transcription must not request or format provider speaker
  diarization. Keep `enable_speaker_diarization=False` for live pipelines so
  single-speaker dictation inserts plain text. File and YouTube jobs may enable
  diarization where the provider adapter has stable anonymous speaker output.
- Azure MAI-Transcribe-2.5 and MAI-Transcribe-2 default to `enhancedMode.modelOptions.transcribeStyle=clean`
  in the shared request builder for every product workflow, including Live Mic.
  Direct File/YouTube/Podcast and Meeting finalization additionally request
  top-level `diarization.enabled=true` and `modelOptions.timestamps=word`.
  Preserve native phrase speaker IDs, complete word timestamps, and the live
  no-diarization boundary. Legacy explicit MAI-1.5 verbatim callers remain valid.
- Live Mic may broadcast `InterimTranscriptionFrame` text as replaceable UI
  preview, but it must never append, persist, or inject that text. Only provider
  `TranscriptionFrame` finals enter the transcript and text injector; this also
  applies to ElevenLabs manual-commit realtime transcription. A repeated final
  that the record and injector drop is broadcast without text, so the live
  view clears its interim preview without showing the repeat.
- Keep Silero/Pipecat VAD opt-in through `SCRIBER_SEGMENT_SPEECH_WITH_VAD` and
  the Settings toggle only for segmented/async Live Mic routes. A
  provider-native realtime route must never construct, attach, or replenish a
  Silero analyzer, even when the persisted preference is enabled; Settings must
  show that effective switch as off and disabled, and selecting that route must
  discard an unused analyzer warmed for the previous provider. HTTP-style
  providers use one synthetic recording-wide segment flushed on stop when
  Silero is off. Saving the disabled setting must not import the heavy pipeline:
  discard an already-loaded analyzer immediately or record one deferred discard
  for the in-flight/next lazy import. Cleanup failure is diagnostic-only and
  must never roll back the persisted setting. When enabled, VAD may split
  eligible HTTP-style live STT at pauses. Live Soniox uses its native semantic
  endpointing without local SmartTurn; Meeting Smart Turn remains a separate
  preview feature. In Settings, classify only original-provider native streams
  as cloud realtime. Keep segmented uploads such as Scriber's current Mistral
  route and Groq in the cloud async/segmented/batch group, sorted there by the
  displayed error rate.
- Settings obtains exact effective provider model names from the backend and
  shows `Model Name` under the current provider. Do not invent a model slug for
  APIs without a model selector; label that case as the provider default.
- All PDF exports (interactive full transcript, summary-only transcript,
  Meeting PDFs, and `.eml` attachments) use the single canonical backend PDF
  renderer (`src/export.py` / `src/meeting_export.py`). The WebView does not
  bundle a duplicate WASM PDF engine, and Tauri CSP keeps `script-src 'self'`
  without `'wasm-unsafe-eval'`. The versioned `export/document` JSON endpoints
  remain safe structured metadata endpoints and never include Outlook or
  speaker-mapping addresses.
- New File and YouTube summaries are stored as safe semantic HTML. The editable
  content prompt is always followed by Scriber's mandatory HTML output
  contract, which owns the editorial hierarchy while the frontend owns all
  typography, spacing, color, and interaction. Keep model output free of CSS,
  classes, ids, scripts, arbitrary attributes, and document wrappers; normalize
  and sanitize before persisting `summaryFormat=html`, then sanitize again in
  the WebView. Model links are reduced to plain text so untrusted transcript
  content cannot navigate the main WebView. A completed HTML summary requires a
  non-empty first `section` with `h2` title and `p` standfirst; reject empty or
  unstructured sanitized output. Legacy summaries remain Markdown. The first
  release carrying the HTML-summary prompt contract must replace every prompt
  stored by an older installation exactly once and persist a versioned marker
  in `settings.json`. Once that marker exists, later user prompt edits remain
  authoritative and must never be reset by startup. Persist this migration
  through the JSON-only path so it cannot rewrite `.env`.
- Transcript summaries through OpenRouter, Cerebras and Gemini are streamed for
  the open window (`summary_preview` in `src/summarization.py`). It stays one
  request. `src/runtime/generation_stream.py` rebuilds the unstreamed response,
  so length limits, abnormal stops, the HTML contract and fallbacks are checked
  as before. Only a finish reason proves a complete text. A stream that breaks
  off before one counts as an interrupted body, and one that ends with `[DONE]`
  or reports an error counts as an abnormal stop. Once a finish reason has
  arrived, a broken connection must not cause a second paid request.
  Dictation and Meeting generations are not streamed.
- Modulate realtime follows the provider's binary-audio plus empty-text EOS
  protocol and emits finalized `utterance` text only. Do not enable aiohttp's
  client heartbeat: its half-interval PONG deadline can terminate a valid
  finalization as close code 1006, while the explicit 30-second final-response
  timeout already bounds shutdown. The outer Modulate pipeline stop must remain
  longer than that provider timeout so its ErrorFrame and cleanup complete.
- Once a streaming Live Mic provider has delivered its final text and stopped
  its receive loop, hand the trailing WebSocket closing handshake to the
  app-owned cleanup supervisor (`close_transport_in_background`) so `stop()`
  does not hold back post-processing, deferred insertion, or the next dictation
  for a remote close RTT or timeout. Standalone callers without a cleanup
  supervisor and sealed shutdown paths continue to close inline, and backend
  shutdown drains these background closes before closing the shared HTTP pool.
- Live microphone post-processing is opt-in per session through the second
  hotkey. When active, suppress pipeline raw-text injection, wait for final STT
  text after stop, then route it to the explicitly selected cloud provider or
  local GGUF engine. The cloud path keeps the configured `${output}` prompt,
  keeps the general cross-provider fallback inside one seven-second model-
  routing deadline by default, preventing a serial retry chain from delaying
  insertion without bound. Its default latency lane uses low OpenRouter
  reasoning, the explicitly selected `POST_PROCESSING_FALLBACK_MODEL`, one
  semantic generation, and no replay of an interrupted response-body request.
  A confirmed 401/403 credential rejection bypasses that exact primary
  model/credential pair until
  the key/model changes or the process restarts; HTTP 402 quota failures use a
  60-second circuit, while request-specific 400 and transient failures are not
  cached. These overrides are task-local and must not change Meeting or ordinary
  summary routing. The complete primary/fallback route holds one provider-HTTP
  transport lease: shutdown seals new work immediately but the last active
  borrower owns cancellation-safe session closure, so it cannot close the pool
  between primary and fallback. OpenRouter, Cerebras, Gemini and Meta use that
  lease when available and keep their per-request timeouts. Cloud adapter
  imports can overlap recording without starting a generation.
  `SCRIBER_LIVE_POST_PROCESSING_TIMEOUT_SEC` may
  tune the deadline from 0.05 to 30 seconds for diagnostics. A provider failure
  or deadline expiry retains and inserts the raw transcript immediately.
  Only a successfully accepted cloud fallback may request the authenticated
  Tauri `postProcessingFallbackNotify` shell command and publish the versioned
  `post_processing_fallback_used` event. The native Windows toast is the normal
  hidden/background-main-window path, but it may acknowledge acceptance only
  after the WinRT notifier reports `Enabled` and accepts `Show`. Isolate that
  call on the dedicated fail-fast notification worker; never hold the event-ID
  history lock across WinRT or consume an unbounded shared shell IPC worker.
  Carry the same bounded event ID through shell IPC, retain the last 100 accepted
  IDs in the shell, and start the original 750-ms post-injection deadline before
  executor admission. The event carries `desktopNotificationAccepted`; the app-
  global frontend bridge owns a deduplicated in-app toast when the foreground
  main window owns delivery or native delivery was unavailable. Keep a native-
  rejected event in the authoritative WebSocket state for at most two minutes so
  a transiently disconnected WebView can replay it by the same event ID. Primary
  success, failed fallback, raw-text
  fallback, and local polishing must use neither path. Settings exposes only
  supported OpenRouter fallback choices and persists the selection independently
  from the primary post-processing model.
- Local polishing uses only the pinned LFM QAD prompt, policy and `qad_q4_0`
  model for Live Mic. Keep File and YouTube jobs out of this path. One
  seven-second deadline covers queueing, verification, startup, generation
  and validation. On failure or expiry, insert the raw transcript and never
  send it to a cloud fallback. A cold start may finish for the next dictation
  without receiving the expired prompt. If generation stalls, retire the
  server and confirm it has exited before starting a replacement.
  Local prewarm must wake an existing idle llama.cpp process as well as start
  a missing one. Its authenticated empty `/tokenize` request resumes b10158
  without inference or prompt-cache changes. Neither `/health` nor `/props`
  wakes sleeping models. Schedule the wake under the manager's runtime lock
  at capture start, with a separate 15-second timeout.
- Azure MAI defaults to `MAI-Transcribe-2.5`.
- Migrate the exact app-persisted `mai-transcribe-1.5` and `MAI-Transcribe-2` defaults to that model;
  preserve explicit process overrides and unrelated custom model values.
  Retain the exact 1.5 and 2 capabilities and MP3 preparation for explicit overrides
  and already frozen jobs, including recovery of durable provider results.
- Keep `SCRIBER_AZURE_MAI_MODEL=mai-transcribe-1` available as region/resource
  fallback.
- Azure MAI sends `SCRIBER_CUSTOM_VOCAB` as `phraseList`. Microsoft documents
  up to 10,000 terms for 2.5 and 200 for 2.
- Azure MAI uploads fitting MP3s directly. For structured MAI models, remux
  MP3s with leading ID3 metadata before the first upload, copying the audio
  packets without re-encoding. Transcode non-MP3 inputs to mono 64-kbit/s MP3
  and encode live PCM buffers to MP3 before upload. The Live Mic controller
  enables capture-time encoding by default with a post-stop PCM fallback
  before upload. Standalone services and the replay control default to
  post-stop encoding. Live Mic can send a rewound, in-memory MP3 spool
  up to 2 MiB as a known-size multipart payload.
  Stream larger or disk-backed spools and preserve the original source for
  replay transports. Keep the pool's connection deadlines separate from the
  overall response budget. Do not restore WAV upload without measured provider need.
- `openrouter_stt` is the separate active OpenRouter route for Microsoft
  MAI-Transcribe-2.5. Keep its exact model fixed to
  `microsoft/mai-transcribe-2.5`, reuse the existing `OPENROUTER_API_KEY` used
  by OpenRouter summaries and post-processing, and send base64-encoded MP3
  in the `input_audio` field of a JSON request to `/api/v1/audio/transcriptions`.
  New 2.5 requests enable `provider.options.azure.enhancedMode.enabled` and set
  `provider.options.azure.enhancedMode.modelOptions.transcribeStyle` to `clean`.
  For eligible File and YouTube jobs using MAI 2.5 or 2, request `verbose_json` with
  word timestamps. Preserve plain JSON for MAI-1.5, frozen `final_text`
  attempts and buffered live dictation. This route supplies no native speaker
  labels. Omit `SCRIBER_CUSTOM_VOCAB` and Azure `phraseList`. The direct
  `azure_mai` route has its own credential, endpoint and preparation path.
  Frozen OpenRouter work on version 2 or 1.5 retains its exact capability and request model.
  All new file/YouTube and buffered live uploads use MP3 regardless of duration.
  Non-MP3 imports and live WAV spools use mono 64-kbit/s MP3 before upload.
  A capture-time file is optional. An error while Scriber reads it selects the
  PCM fallback, and an error while Scriber closes it never discards a finished
  text or repeats a paid request.
  A dictation that fits one request reuses the evidence of its capture-time MP3.
  For imports, verify the prepared bytes against the complete probe or run a
  fresh probe before planning and again before upload.
  The 2.5 route reserves 4,096 bytes for JSON fields before budgeting for base64.
  Frozen 2 and 1.5 multipart requests retain their 25,000,000-byte raw MP3 limit.
  The logical file route admits up to 2 GiB of
  prepared audio and preserves MP3 originals even above the per-request limit.
  Apply the frozen route's byte and duration limits when deciding whether an MP3
  fits. The part manifest retains original timing for ordered transcript assembly.
  Do not apply the generic lossy WebM ingest compression to OpenRouter MP3s.
  An incomplete sequence must never be published as a successful full transcript
  or automatically replay completed parts; existing durable job fences remain.
  In-budget frozen
  WAV/FLAC jobs retain their exact persisted representation and legacy JSON
  transport with a 25,000,000-byte serialized-request budget. Preparation and
  both serializers enforce their respective source/request limits; generated artifacts
  and request spools are cleaned on failure. HTTP 413 is an `audio_invalid`
  failure, not `internal_bug`.
  File/YouTube failure events use the typed provider category and expose bounded
  HTTP status, public error code, request/response byte counts, operation, and
  canonical reason. Recognize JSON, plain/HTML gateway failures, and nested
  OpenRouter `error.metadata.raw` upstream errors without retaining free-form
  provider messages. Keep these fields in the debug-console allowlist; never
  restore raw response bodies to exceptions, logs, or support bundles.
  Retry confirmed HTTP 429 responses at most twice, within a five-second
  retry-admission window and the original overall request deadline. Respect
  `Retry-After` seconds and HTTP dates; do not shorten a server wait to fit that
  window. Without a valid hint, use bounded exponential backoff with jitter.
  Retain the original audio for an allowed retry. Rebuild the same JSON or
  multipart request for the frozen model because aiohttp closes the uploaded
  stream. Non-seekable audio, explicit credit/spending failures,
  other HTTP errors, ambiguous response timeouts, and cancellation must never
  trigger an automatic replay. HTTP 429 alone does not establish missing
  OpenRouter credit; keep its temporary rate-limit message distinct from 402.
- Failed Live Mic records persist their safe provider message in `step`, with
  only recognized speech in transcript content. Preserve partial speech and
  empty failed history entries. Transcript Detail shows the failure separately
  and excludes legacy error-only content from word counts and copy/export
  actions; the Live Mic history marks failed cards and its copy action uses the
  same `isFailureOnlyContent` rule. Never add an error string as a transcript
  segment. This includes provider-error emergency stops: preserve the failed record
  independently of cleanup errors and caller cancellation. A native cleanup
  retry cannot recover speech after the record reference has been discarded.
  It also includes a pipeline task
  that ends without a stop request; the latter must move INITIALIZING/RECORDING through FAILED before
  IDLE, or the next start ignores its microphone-ready edge. The app-global
  toast bridge suppresses a failed `session_finished` already reported by its
  session's `error` event, because one visible toast would otherwise replace
  the actionable provider message with the generic fallback.
- Meeting analysis has its own short model list in `settings-catalog.ts`.
  Offer the saved OpenRouter summary route and accept canonical OpenRouter
  `author/model` codes just like podcast summaries. Keep direct provider
  credentials separate and add routing suffixes only on dispatch. Changing
  `meetingAnalysisModel` must not change the podcast model or STT provider.
  When retiring a suggestion, preserve the current selection until changed.
  Do not rewrite completed analyses or retry a paid job on a settings change.
- The direct Meta language model is `muse-spark-1.3`. Migrate exact persisted
  1.2 and retired Contributor built-ins to the standard 1.3 model without
  rewriting custom model codes. Reject new Contributor selections. This also
  applies to stored Meeting analysis selections at database initialization;
  keep historical analysis output and model provenance unchanged.
- AssemblyAI defaults to `assemblyai-stt-3-7` for async/batch and
  `assemblyai-stt-3-7-realtime-agent` for realtime streaming. Keep
  `SCRIBER_ASSEMBLYAI_ASYNC_MODEL` and `SCRIBER_ASSEMBLYAI_RT_MODEL` as
  compatibility overrides (e.g. `assemblyai-stt-3-7-realtime` for ambient/live
  captions), and do not restore `universal-3-5-pro` or `universal-3-pro` as the
  release default.
- AWS Transcribe is no longer a supported frontend/backend provider. Keep
  `boto3`, `botocore`, `s3transfer`, `aioboto3`, `aiobotocore`, and Pipecat AWS
  service modules out of the standard sidecar unless AWS support is explicitly
  reintroduced.
- Standard provider packaging uses explicit SDK dependencies instead of broad
  Pipecat provider extras. Keep `google-generativeai` and Google Cloud
  Text-to-Speech out of the standard sidecar unless a product path is
  reintroduced that actually imports them. Gemini summarization and Gemini STT
  use direct HTTP with `GOOGLE_API_KEY`; this is the simple Google path and
  should stay separate from Google Cloud Speech credentials. Direct Cerebras
  summarization/post-processing uses the OpenAI-compatible Cerebras chat
  completions endpoint and `cerebras/gemma-4-31b` is the live
  post-processing default. OpenRouter summarization and post-processing use
  direct HTTP chat completions. Most OpenRouter fallback models use `:nitro`
  variants for throughput-sorted provider routing; `openai/gpt-oss-120b` must
  be routed with OpenRouter provider order `baseten,cerebras` instead of adding
  `:nitro`. Provider error logging in these direct summary paths must never use
  diagnostic tracebacks while API keys, authenticated headers, prompts, or
  payloads remain in local scope; log only a bounded provider/stage and exception
  type. Google Cloud STT uses
  `google-cloud-speech` plus Pipecat's required `google-genai` namespace
  dependency. Pipecat cancels its Google stream on stop and abandons it at the
  four-minute rotation while the open utterance is still interim; Scriber's
  Google subclass instead ends the request stream (gRPC half-close), drains the
  finals with a bounded wait, and carries the rotation chunk to the next
  stream in order. OpenAI live STT uses Pipecat's OpenAI Realtime STT service with
  `gpt-live-transcribe`, while `openai_async` uses the direct OpenAI Audio
  Transcriptions HTTP adapter with `gpt-transcribe` (legacy `gpt-realtime-whisper`
  and `gpt-4o-mini-transcribe-2025-12-15` remain accepted for frozen routes). Keep
  the explicit `openai` SDK and `websockets` dependencies for these paths.
  AssemblyAI batch defaults to `assemblyai-stt-3-7` (32 languages) and realtime
  defaults to `assemblyai-stt-3-7-realtime-agent` (with `assemblyai-stt-3-7-realtime`,
  `universal-3-6-pro`, and legacy `universal-3-5-pro` registered in
  `src/core/provider_audio_formats.py`); Scriber's AssemblyAI subclass adapts
  Pipecat 1.14 turn mode and `language_codes` query serialization for 3.7 models.
  ElevenLabs live defaults to `scribe_v3_live` and Mistral defaults to
  `voxtral-small-transcribe-3-0` (30-minute conservative meeting cap; legacy
  `voxtral-mini-2602` retains its 3-hour cap).
  Groq STT uses Pipecat's `groq` SDK dependency. Pipecat 1.12+ segments
  sentences with the embedded `sentencex` rules and measures loudness with the
  NumPy-only `loudness` package, so the frozen backend bundles neither NLTK,
  Punkt data, SciPy, nor a local `pyloudnorm`; the frozen gate runs Pipecat's
  sentence probes and fails if NLTK is loaded. Speechmatics live uses
  Pipecat's Agent STT service (`/v2/agent`, model `linden-1`) with
  server-side turn detection, because Scriber attaches no local VAD to native
  streams; the Pipecat 1.14 speaker template applies to every final, so only
  diarized files use speaker labels. Pipecat's `stop()` discards its message
  queue before the SDK disconnect flushes the open turn, so Scriber's
  Speechmatics subclass disconnects first while the consumer still runs and
  waits for an in-order marker; keep that flush or the last utterance of a
  dictation or file is lost. Gladia live
  transcription uses
  Pipecat's Gladia service. Its stop waits (bounded) for the socket close that
  follows `stop_recording`, with reconnection disabled first; a final from an
  earlier utterance is not proof that the last one arrived. Gladia file and YouTube transcription use the
  direct pre-recorded HTTP upload/polling API and should not be routed through
  the live WebSocket pipeline. The direct async adapters
  `deepgram_async`, `gladia_async`, `openai_async`, `gemini_stt`, and
  `speechmatics_async` live in `src/cloud_async_stt.py`; keep them as direct
  HTTP/batch adapters unless a measured provider SDK change justifies adding
  more packaged dependencies. Do not add `speechmatics-batch` to the standard
  sidecar while the direct Speechmatics batch API path is sufficient. Gemini
  async transcription uses the Interactions API's exact
  `gemini-3.5-transcribe` model contract. Automatically migrate only an
  app-managed historical default; preserve explicit process overrides and
  reject incompatible values before Files API upload with credential-free
  configuration guidance. Keep
  `onnx-asr[cpu,hub]` in the standard sidecar for the ONNX local-ASR path.
  NeMo/Torch is not exposed as a local provider in Settings.
  Local ONNX file transcription uses the buffered Pipecat service with bounded
  30-second flush chunks. Pipecat no longer carries the legacy transport
  `vad_analyzer` parameter, so file transcription must not depend on transport
  VAD frames to trigger ONNX recognition. Long files and Live Mic dictations
  beyond five minutes flush each completed chunk and preserve every sample.
  Cohere splits audio into clips of up to 30 seconds anyway, so its dictations
  recognize each full clip while the user still speaks. A stop during such a
  clip keeps the remaining audio and its order. A dictation delivers one joined
  final after stop, because consumers drop a repeated final and equal words in
  two clips are real speech. If one clip fails, it delivers only the error:
  a part of the text must never be inserted.
  The service looks for a quiet 100 ms interval in the last ten seconds to
  reduce cuts inside words. Cancellation and the skip flag discard the buffer
  without inference. StartFrame preloads only an installed model. The stop
  budget in seconds is `max(30, 8 + 0.35 × recording length)` for the existing
  ONNX models and `max(45, 30 + recording length)` for Cohere's CPU decoder.
  Both have a 600-second ceiling. Completion releases the wait immediately.
  A selected `onnx_local` primary never falls through to a cloud STT fallback.
  Separate caption, analysis, summary and text cleanup choices still apply.
- Local ONNX WAV input uses the frame format reported by Python 3.15.
  Four bytes can mean PCM32 or IEEE float32. Decode float32 and float64,
  reject non-finite and incomplete frames, mix channels to mono, and limit
  the model input to the normalized range. Keep raw PCM16 and integer
  WAV scaling unchanged.
  The local decoder does not expand any cloud provider's upload formats.
- `src/cohere_model.py` pins the public
  [ryusei-46 export](https://huggingface.co/ryusei-46/cohere-transcribe-2-ONNX/tree/e801bb77ee513e893d351fc9690a3dc60a892dfe)
  of Cohere Transcribe 2. Only explicit model download can fetch its nine
  allowlisted files, with no Hub token or remote code. A mismatched file is
  replaced independently. Require verified SHA-256 values before publishing
  readiness and before opening a cold session. Polls use the marker, lengths
  and modification timestamps. Deletion is confined to this managed revision.
  `src/cohere_transcribe.py` uses the packaged `nemo128` feature extractor,
  the Q4 cross-attention encoder and cached autoregressive decoder on CPU.
  Audio is mono at 16 kHz. Resample streams with `soxr`, split at quiet points
  within 30 seconds, and pass each sample once. Automatic detection and
  explicit language prompts return plain text without word timestamps.
  Both graphs use half of the logical processors, from 2 to 12, without
  spinning. The feature extractor uses one thread.
  The two CPU sessions are shared across live and file paths under one
  inference lock. The alignment output and a second Silero model are unused.
  The local provider session reserves its model for the entire buffered
  pipeline, including the final flush. Reserve each preload, load and inference
  before submitting it to the executor. Release it when the worker finishes,
  even if its asyncio waiter was cancelled while the worker was still queued.
  Cancellation signals the CPU worker between decoder calls. Discard partial text.
  For YouTube, defer checking the
  frozen audio model until captions and durable results have been ruled out.
- New local Meeting captures and imports pin `initialOnnxModel` before
  calendar lookup or upload. Both tracks and retries use the original choice.
  Explicit full retranscription takes precedence. Existing recordings without
  the new field retain the previous resolution. Keep model files available
  throughout active capture, pause, import and finalization. An idle Cohere
  session may release RAM during capture and reload after stop. Keep one
  session across both tracks, including settings changes and concurrent use
  of another model. A switch may temporarily retain other leased models.
  Retire them on last release and keep a single idle dictation model warm.
  Persist each Cohere result before starting the next track. Release a
  meeting-only session before either speaker pass, waiting only for an
  eviction this finalizer initiated. On abort, a remaining worker or other
  active user owns the last release. Other providers retain their per-track
  speaker processing and paid-call recovery order.
- Preserve the existing Parakeet download formats.
  Primeline Parakeet support uses ready Hugging Face artifacts only; Scriber
  must not quantize this model on end-user machines. Preserve `fp32` through
  `geier/deskscribe-parakeet-primeline-onnx` with the manifest/checksum-backed
  archive flow: download ZIP + manifest + sha256 file, verify the archive
  SHA-256, extract the required ONNX Runtime files into the local model cache,
  and load the extracted directory through `onnx-asr`. Preserve `int8` through
  the trusted `Buttermilk03/parakeet-primeline-onnx` repo and its ready
  `encoder-model-int8.onnx` / `decoder_joint-model-int8.onnx` files.
- FFmpeg Profile B is the standard Windows bundled media-tool path. Gyan
  Essentials is explicit fallback only. Profile B must include both the WAV
  demuxer and WAV muxer: local ONNX ASR and the optional Sherpa speaker
  post-process normalize WebM/other media into mono 16 kHz PCM WAV.
- Keep ffmpeg and ffprobe bundled in the standard installer. `-SkipBundledFfprobe`
  is an experiment, not the release default.
- YouTube transcription prefers manual subtitles and then automatic captions by
  default. Keep `youtubePreferCaptions` persistent in writable runtime settings,
  fall back to provider audio transcription when captions are unavailable, and
  do not expose the preference as an inline control on the YouTube page.
  Resolve the video ID from the selected YouTube host and path or a single
  watch query parameter. Discard results from superseded searches. Serialize
  manual starts, history retries and browser imports. Keep a pending browser
  handoff until it can start, and preserve the current page on late responses.
- Standard YouTube builds pin `yt-dlp[default]==2026.8.19` with matching
  `yt-dlp-ejs==0.8.0` and the locked QuickJS-ng `0.15.0` engine behind
  `scriber-quickjs-wrapper`. Stage `qjs.exe`, `qjs-engine.exe`,
  `LICENSE.quickjs-ng.txt`, and `js-runtime-manifest.json` as one indivisible
  bundle. The wrapper accepts only the exact `--script FILE` protocol, verifies
  the patched engine identity, bounds input/output/memory/runtime, prevents
  native module and secondary-process use, and cleans up its child through a
  Windows job. Keep its internal timeout/child-reap and capability-boundary
  tests in the build verifier. Frozen resolution must bind the wrapper, engine,
  manifest, and license to the committed app-layer trust root and require the
  exact wrapper self-test; the installed manifest must never authenticate its
  own file identities. Run that synchronous attestation off the aiohttp event
  loop and reuse its result for yt-dlp's library path and the source/dev-only
  subprocess fallback. Frozen builds import the exact pinned PyInstaller
  package and fail closed if it is unavailable; never stage a pip/distlib
  `yt-dlp.exe`, because its embedded shebang names the build-machine Python.
  Do not fall back to a raw QuickJS executable.
  The NSIS postinstall hook must continue deleting exactly the superseded
  `backend\tools\ffmpeg\deno.exe` and path-bound `yt-dlp.exe` so an in-place
  upgrade matches a clean install.
  Let current yt-dlp defaults select YouTube player clients; do not restore the
  stale forced `android,web` client pair. Every returned download must pass
  ffprobe container and audio stream validation before transcription. Keep
  malformed/incomplete downloads retryable and never report them as download
  success.
- Keep PySide6, customtkinter, and Tk overlay fallbacks out of the standard
  sidecar. Installed recording overlay rendering is owned by Tauri/Rust.
