# Scriber Architecture

Last verified: 2026-09-08

This document describes the current implementation. It replaces older scattered
architecture notes and should be updated when ownership boundaries change.

## Runtime Overview

### Meta Muse Voice Transcribe (verified 2026-09-02)

`src/meta_stt.py` owns the two Voice API contracts for
`muse-voice-transcribe-1.0`. `meta_stt` authenticates the WebSocket in its first
JSON frame, sends paced raw mono PCM16, and uses provider-native ENDPOINTING.
Interim hypotheses are replaceable `InterimTranscriptionFrame` previews, never
durable text. Completed turns are keyed by `turnId`, emitted in speech-start
order, and deduplicated. Neither `transcript.final` nor `speechEnd` commits a
turn. Stop drains admitted audio, sends `endStream`, and waits for close 1000;
errors or unfinished turns cannot become successful completion. The receiver
belongs to an `AsyncTaskSupervisor`, and the application retains ownership of
the shared HTTP session.
Connection setup, audio sends and socket closure share one lock. Audio waits
for handshake acknowledgement and rechecks shutdown state after waiting for
startup or pacing; cancellation cannot leak a socket or send queued audio.

`meta_stt_async` buffers one recording in the existing disk-backed PCM spool
and submits one multipart HTTP request on normal stop. Cancel discards it.
The same HTTP path serves File, YouTube and Meeting finals. It uses buffered
JSON (`Accept: application/json`), not SSE or a speculative job-polling API.
Both routes use `MODEL_API_KEY`; no model weights or additional dependencies
are required. The immutable route binds the model, vocabulary, language,
endpoint identity and exact audio-format capability. WAV pass-through also
checks sample rate and channel count. `DIARIZATION` is requested only for
speaker-enabled file/Meeting results; normal live dictation has no speakers.
Native turns remain `provider_segment` evidence and never become fabricated
word timestamps. Uploads are limited to ten minutes and 32 MB including
multipart overhead; realtime sessions are limited to one hour. There is no
automatic replay after failure, no session resumption and no automatic
long-recording splitting.

Protocol sources: [guide](https://dev.meta.ai/docs/speech-to-text),
[upload](https://dev.meta.ai/docs/api-reference/voice/transcribe),
[realtime](https://dev.meta.ai/docs/api-reference/voice/realtime),
[schemas](https://dev.meta.ai/docs/api-reference/voice/schemas).

### Application components

Scriber is a hybrid desktop app:

- Tauri 2 shell for installed Windows desktop runtime.
- React 19/Vite 8 frontend rendered inside the Tauri WebView or browser dev
  server. Its build is Vite-only and uses the repository-pinned Node.js 26.12.1;
  no Express server, database scaffold, or server-side bundle participates in
  the desktop runtime.
- Python `aiohttp` backend for local REST, WebSocket, mic recording, provider
  work, media preparation, persistence, logs, and support bundles.
- SQLite database for transcripts and metadata.
- Layered packaged backend: a stable PyInstaller onedir runtime plus a physical,
  checksummed `backend/app` overlay containing current first-party Python code.

The frozen runtime starts `backend_runtime.launcher`, validates its runtime
manifest, validates the exact file set and SHA-256 of the application overlay,
prepends `backend/app` to `sys.path`, checks the staged Scriber version, and only
then imports `src.backend_worker`. The runtime cache therefore contains no
`src` package and can survive ordinary backend-code changes; the complete
composed sidecar remains independently cacheable for exact hits.

The runtime contract pins Pipecat 1.14 and enumerates the exact direct
`pipecat.*` modules used by `src`. An AST parity gate prevents application code
from importing a module that PyInstaller did not freeze. Contract revision 9
moves to Pipecat 1.14: it adds the `loudness` and `sentencex` runtimes and
`pipecat.utils.types`, and drops the local `pyloudnorm` compatibility package.
Contract revision 5 introduced Pipecat's canonical `PipelineWorker` and `WorkerRunner` modules and
freezes the `audioop-lts` PCM RMS runtime, while preserving the revision-4
bounded YouTube holdout probe and revision-3
`pipecat.transports.base_input` addition. Changing that revision invalidates the
stable runtime cache instead of reusing an incomplete packaged interpreter.
Revision 8 additionally binds the RSS parser's standard-library dependencies
(`html`, `email.utils`, `ipaddress`, and `xml.etree.ElementTree`), with an offline
feed/DTD-rejection probe in the frozen-runtime import check.
Revision 10 explicitly freezes and probes `wave` and Windows `winsound` for the
Meeting device-test tone; standard-library modules used only by the application
overlay still need this runtime dependency contract.

The installed app is local-first. The backend binds to loopback, and the Tauri
supervisor injects a per-run session token for local control endpoints.
The shell initializes Rustls's existing Ring provider before starting its IPC
or Tauri threads. Both blocking and asynchronous Reqwest clients must be usable
before any updater check; updater initialization is not a transport prerequisite.

Backend launch remains disabled until the first desktop setup action atomically
binds Tauri's package version and resource directory. Tauri may create WebViews
before that setup callback; early status/start/restart commands must therefore
defer without probing, attaching to, or spawning a backend. The internal Cargo
package version is never a fallback for the backend's application version.

The existing native supervisor also emits an empty `backend-status-changed`
event when readiness, running/starting state, or backend URL changes. The frontend
registers its listener before querying authoritative status; events request a new
query rather than supplying trusted state. An event during a pending query
reserves one follow-up. Listener setup has a bounded fallback, and periodic/focus
checks remain available. Live Mic and Command Palette consume the stable health
action context, and their `RuntimeShell` parent consumes only the separate
boolean online context, so timestamp-only updates do not rerender routed pages.

Each WebView loads its initial locale catalog and selected main, tray, or overlay
module concurrently. Rendering waits for both; overlay transparency markers are
set before importing its module. No extra window module is preloaded.

## Main User Workflows

Live mic:

1. Tauri registers the configured global hotkey.
2. Hotkey calls backend live-mic endpoints. A second optional post-processing
   hotkey calls the dedicated live-mic post-processing endpoint; the normal
   hotkey always keeps plain STT output.
3. Without a valid warm lease, Python resolves the microphone under the
   PortAudio guard. Always-on idle prewarm instead binds the already-resolved
   PortAudio/native route to its exact prewarm ID, so the hotkey path does not
   repeat device inventory or compatibility probing.
4. A matching idle WASAPI prewarm stream is promoted in place: Rust validates
   the currently requested actual endpoint, attaches the capture frame pipe,
   emits the rolling snapshot plus bounded handoff tail as prebuffer, and then
   continues live audio from the same running `IAudioClient`. Format, endpoint,
   or handoff failures fall back to a fresh replacement client without replaying
   incompatible prebuffer audio.
5. Pipecat/provider pipeline processes audio.
6. Transcript text is injected into the active app and saved to SQLite. When a
   session was started through the post-processing hotkey, pipeline raw-text
   injection is suppressed and the completed live transcript follows the
   selected polishing engine. Cloud keeps the configured `${output}` prompt;
   cloud keeps its cross-provider fallback inside a bounded seven-second model-
   routing deadline before raw-text fallback. Its Live-Mic-only fast lane uses
   low OpenRouter reasoning, one semantic attempt against the explicitly
   selected OpenRouter fallback model,
   disables response-body request replay, and bypasses a credential-bound
   primary after a confirmed authentication rejection. One route-wide HTTP
   transport lease lets an already-admitted primary/fallback workflow finish
   while shutdown seals new work; its cancellation-safe finalizer closes the
   session only after the last borrower exits. Ordinary summaries keep their
   existing reasoning, model, and retry policies. The local path is QAD-only
   and can use only the LFM2.5 350M Production QAD-Q4_0 GGUF with the bundled
   llama.cpp runtime. The public immutable model is installed on demand after
   anonymous byte verification; no Hugging Face credential enters this path.
   After the cleaned text is handed to injection, a successful cloud fallback
   asks the authenticated Tauri shell IPC boundary for a native Windows toast.
   The shell first requires Windows to report notifications enabled for the
   installed application and then submits the toast on a dedicated, single-
   owner worker with a bounded result wait; this prevents a blocked WinRT call
   from consuming the shared shell IPC worker pool. The request deadline starts
   before executor admission and remains inside a 750-ms post-injection budget.
   The shell retains a bounded set of event IDs accepted by Windows. The backend
   then publishes one versioned, session-bound event carrying whether Windows
   accepted the native notification; the global frontend bridge deduplicates it
   and shows the same substitution as an in-app toast only when the main window
   owns delivery or the native route was unavailable. A native rejection is
   retained in the authoritative WebSocket state for two minutes, so one brief
   WebView disconnect does not lose the in-app notice. Primary success,
   failed fallback, raw-text fallback, and local polishing use neither
   notification path. A local failure returns the original transcript and never
   falls through to cloud. File and YouTube jobs do not use this path.
7. Frontend receives versioned WebSocket state, audio, transcript, history, and
   successful post-processing fallback events used for the in-app notification
   fallback.
8. On stop, Always-on capture hands the endpoint back to a replacement idle
   prewarm before releasing the recording stream. Provider finalization then
   continues without turning off the Windows microphone indicator. Only real
   Pipecat `SegmentedSTTService` instances and providers explicitly classified
   as `vad_flush_before_end` finalize a VAD segment before EndFrame. Segmented
   HTTP services finish inside the awaited flush; asynchronous realtime commits
   continue immediately when their newer final-generation event arrives, with
   no fixed settle delay.
   Terminal-buffered providers such as Azure MAI finalize through EndFrame
   without entering that path. The old capture pipe is marked as a pending
   external handoff before Tauri starts the replacement, so its expected EOF is
   not reported as a Rust mid-session audio failure.

YouTube:

1. Frontend search/URL lookup calls backend YouTube endpoints. Alternatively,
   the Chrome Manifest V3 extension extracts the current public video ID and
   opens the versioned `scriber://youtube/transcribe` desktop link. The shell
   validates the exact scheme, host, path, version, video-ID shape, and bounded
   visible metadata before it creates an app navigation request.
2. A user-scoped, expiring local handoff carries a validated link to an already
   running tray instance without exposing the backend session token or opening
   the protected loopback API to extension origins. The authenticated WebView
   consumes the one-shot navigation parameters and starts the normal durable
   YouTube job.
3. Backend asks yt-dlp for manual subtitles first, then automatic captions. The
   persistent `youtubePreferCaptions` setting defaults to enabled in the writable
   runtime data directory. If no usable track exists, the job falls back to the
   configured STT provider and audio workflow.
4. The fallback uses pinned current `yt-dlp`, bundled EJS challenge scripts, a
   manifest-bound QuickJS-ng engine behind Scriber's bounded file-protocol
   wrapper, and bundled ffmpeg/ffprobe. Frozen resolution accepts only the
   four-file wrapper bundle under `tools/ffmpeg`, never a raw `qjs` from
   `PATH`. yt-dlp is imported from the exact PyInstaller-frozen package; the
   installer does not carry a path-bound pip/distlib launcher, and a missing
   frozen package fails closed. yt-dlp owns current YouTube player-client
   selection; Scriber does not force stale client names. Every downloaded file
   must pass ffprobe audio/structure validation before it can reach a provider.
5. `src.youtube_login` provides opt-in sign-in without a browser extension.
   GET/POST/DELETE `/api/youtube/session/login` use the existing authenticated
   HTTP lane; merely checking status never opens a browser. The manager starts
   only a discovered Chrome/Edge executable with its own fresh temporary profile
   and loopback debugger. The sign-in target lives in an isolated private
   context with `disposeOnDetach`, never in the default or a user's profile.
   It requests cookies for `https://www.youtube.com/` only; credentials/login
   fields and unrelated browser tabs are never inspected. Cancellation, timeout
   and shutdown join owned-process cleanup. Cookies stay in memory; the empty
   default profile is removed best-effort after closure. Session revisions
   prevent a late window from replacing a newer import or disconnect. A UI-owned
   attempt ID and transcript identity resume the failed video once, while an
   unmounted or repurposed view never does. Browser/protocol timeouts are distinct
   from the five-minute user sign-in deadline.
   The recovery control also links to the official Chrome Store listing and
   leaves installation confirmation to Chrome.
6. The optional browser extension can transfer the YouTube session automatically after
   its optional cookie/YouTube/local-Scriber permissions are explicitly granted
   in the toolbar popup. A short-lived, one-use offer is bound to the extension
   official Store extension origin and video. Only the authenticated app's browser-import handler can
   accept it; the extension then posts cookies to the narrow loopback upload
   lane before extraction starts. Capabilities/cookies never enter deep links.
   Upload also compares the session revision captured at acceptance, so a late
   handoff cannot overwrite a newer import, sign-in or clear. Manual import and
   clear revoke pending offers and wake their waiters. Both extension and backend
   filter foreign domains and require a non-empty account cookie; anonymous
   visitor cookies never replace a session. Missing optional permissions never
   block a video deep link. The frontend queues observed video handoffs through
   session acceptance and job creation. Manual Netscape import
   remains under advanced settings. `src.youtube_session` validates a bounded
   YouTube-only HTTPS cookie set and holds it in memory for at most two hours
   or until backend exit. Each caption/audio extractor gets a private copy.
   GET/POST/DELETE `/api/youtube/session` use the existing HTTP security lane,
   return only loaded status, and never persist credentials. Loaded status does
   not prove that YouTube accepts the session. Clear/expiry affect future
   extractors; an already-running download retains its private jar. The source
   subprocess fallback fails closed when a session is loaded. Browser-wide
   cookie extraction and cookie files on disk are not used. The pinned
   compatibility adapter fixes the incomplete TV client identity from upstream
   PR 17723 and asks EJS only for challenge results, keeping the existing 4 MiB
   wrapper output limit and all capability restrictions intact.
6. Persistent job metadata tracks the caption preference, download, media
   preparation, transcription, summary, retry, resume, cancel, and completion.
7. Transcript and summary are saved as a `youtube` transcript. A pending summary
   remains a processing state in Recent videos even after transcript persistence.

File:

1. Frontend uploads audio/video using multipart request.
2. Backend enforces upload limits and writes chunks off the event loop where
   practical.
3. Video/audio is normalized through ffmpeg as needed.
4. Provider transcription and optional summarization run as a persistent job.
5. Transcript and summary are saved as a `file` transcript.

Meetings:

1. The **Meetings** tab creates a durable meeting row with a frozen
   transcription mode and provider snapshot before capture. Only one meeting
   may own capture at a time. The mode is selected in Settings, not on the
   start surface: `live_final` adds best-effort live text and then a canonical
   final pass; `final_only` records locally and opens no live STT connection.
2. One crash-isolated Rust audio-sidecar process opens WASAPI microphone and
   loopback sources at 48 kHz in shared mode; it never opens a camera/video
   device. The microphone and loopback frames are downsampled to 16 kHz before
   the single pinned LocalVQE v1.3 model reduces echo, noise, and reverberation.
   The relay initializes the model and connects consumers before opening its
   upstream capture pipes, so cold model startup cannot overflow producer buffers.
   Its 256-sample inference hops are adapted to the 160-sample transport frames;
   the relay holds at most four frames, removes the native one-hop pre-roll,
   and flushes the final partial hop before EOF. All three tracks retain the
   original capture timestamps and sample counts. The old `aecEnabled` switch
   controls this joint enhancement; the legacy `aecDelayMs` input is accepted
   for compatibility but LocalVQE estimates delay internally.
   Its private endpoint inventory covers capture and render flows; the
   token-protected Meeting API exposes only friendly labels and hashed IDs for
   explicit route selection. Automatic selection follows the Windows console
   role. A separate communications default is labeled for calls. If an explicit
   endpoint disappears, setup keeps its selection and blocks start until the
   device returns or the user selects another endpoint.
   The setup panel requests a three-second local test on the dual-capture/AEC
   path. It computes bounded RMS/peak statistics and discards the frames without
   persistence or provider calls. The optional Windows test tone is offered
   only for default playback. A new selection invalidates the displayed result.
   Silent PCM below the meter floor of -60 dBFS does not count as a signal.
   Live meters flag missing updates after three seconds independently per track.
   On pause/stop, the relay also returns bounded render-active energy counters
   and a raw-to-clean microphone attenuation value. Python preserves at most 20
   sanitized native-stop snapshots in meeting metadata; relay errors become a
   boolean health flag and raw error text is not retained. This is diagnostic
   evidence, not a perceptual quality score: release calibration uses a
   dedicated remote-only render-active capture session, while double-talk is
   evaluated separately.
   The physical Teams/Zoom/Meet release profiles must still confirm that each
   conference client's microphone and camera remain active during capture;
   shared-mode implementation evidence does not replace coexistence evidence.
3. Python persists raw mic, AEC-clean mic, and system PCM into 30-second WAV
   chunks. Cross-filesystem publication uses a recoverable two-phase protocol:
   close and fsync a deterministic `.partial.wav`, hash it, persist a `prepared`
   chunk row, atomically rename it, then mark the chunk `complete` and replace
   its checksum-protected transcript checkpoint in one SQLite transaction.
   Startup reconciles verified `prepared+partial` and `prepared+final` states;
   missing or mismatched artifacts become explicit gaps/quarantine. Legacy
   rowless final WAVs are adopted only when canonical sequence, WAV shape,
   digest, and start offset are unambiguous. New code never creates rowless
   final WAVs.
   Schema-v3 checkpoints store source-specific durable frontiers without copying
   the complete transcript into every row. Every twentieth 30-second sequence is
   a compact full base; intervening rows contain only new segments plus their
   per-source frontiers. A delta also carries a redundant prior-base fallback,
   so recovery can bypass one corrupt newest base. Superseded payload bodies are
   pruned to bounded tombstones while row metadata remains available. A final
   live segment is included only through that segment source's complete
   mic/system frontier; one longer track cannot claim durability for another.
   The scalar cutoff is derived compatibility metadata, not proof that all
   sources reached it. On startup Scriber walks backward to the newest
   SHA-256-valid recoverable base/delta chain and restores only missing live
   segments before marking the meeting interrupted. It never overwrites
   transcript updates that survived the crash. Live captions use clean mic plus
   system audio; raw mic remains a recovery/debug source and is never sent as
   duplicate speech.
   After commit, the backend publishes only redacted checkpoint metadata and
   committed final segments over the versioned WebSocket contract. The frontend
   patches exact Meeting caches incrementally. Import progress is monotonic and
   uses HTTP polling only while the shared WebSocket is disconnected. Selection,
   reconnect, and terminal transitions reconcile only the affected collection,
   capability, detail, or import keys; child caches and paid ephemeral speaker
   suggestions are not discarded by a broad prefix invalidation. The complete
   Meeting is not polled during steady live capture.
   Native Capture and the durable recorder start before optional live STT on initial
   start, resume, interrupted recovery, and default-device reconnect. Each
   Soniox live source in `live_final` then runs as a best-effort preview with an independent
   reconnect supervisor. Missing credentials, initialization failure, or a
   later disconnect never blocks the recorder: bounded live queues may drop
   preview frames, one visible gap is emitted per outage, reconnect attempts use
   bounded exponential backoff, and provider-relative timestamps are rebased
   onto the shared meeting timeline after recovery. The first failure or
   live-queue overflow is surfaced immediately as a visible degraded-preview
   state; it never implies loss from the upstream durable recorder.
   Soniox realtime diarization is enabled on the system-audio preview stream;
   the microphone preview remains the local `You` stream. Final live tokens are
   split into contiguous speaker runs with their own timestamps instead of
   collapsing a provider turn to its majority speaker. Raw speaker ids are
   normalized by first appearance and namespaced to one WebSocket epoch because
   Soniox may reuse them after reconnect. Canonical post-meeting transcription
   remains authoritative.
   Recorder write failures are independently watched: disk-full stops capture
   visibly as `meeting_storage_full`, retains completed chunks, and leaves the
   open partial for startup quarantine instead of publishing it as complete.
   In `final_only`, this entire provider-preview branch is skipped on start,
   pause/resume, crash recovery, and device reconnect; durable recording,
   checkpoints, finalization, speaker processing, and analysis are unchanged.
   Optional Smart Turn V3 runs only on the clean microphone preview stream. It
   may hold and merge an early Soniox endpoint when the local ONNX analyzer
   reports an incomplete phrase, but it never gates durable recording, system
   audio, or the canonical post-meeting transcript. Analyzer failures fall back
   to provider endpointing and remain visible only as redacted counters. The
   preview speech gate and bounded UI level calculation share
   `src.runtime.pcm_audio` backed by `audioop-lts`; one trailing partial PCM16
   byte is ignored consistently at capture boundaries.
4. Pause arms the Python readers for an intentional disconnect before releasing
   native capture, commits any valid in-progress WAV through the normal
   two-phase path, and records a timeline gap. This ordering is required because
   Windows named pipes may report `OSError` rather than a clean end-of-stream;
   resume must open fresh pipes at the next durable sequence instead of
   colliding with the preceding `.partial.wav`. A rejected native command
   disarms the boundary, while unplanned reader/storage failures still reach the
   capture watchdog. Stop and default-device reconnect use the same ordering.
   Stop then validates chunk hashes/headers, prepares the individual audio
   tracks and a synchronized Opus mix, and runs final provider transcription. Provider-native word
   or utterance times become canonical segments; explicitly marked estimated
   timing is used only when a provider has no structured timestamps. The
   verified duration is passed into the frozen route so upload, batch, and poll
   timeouts scale through the 18,000-second target while remaining hard-capped.
   The UI combines this capture/storage result with the selected final STT
   route: Soniox/Soniox Async, AssemblyAI, Azure MAI, and Local ONNX are
   currently marked five-hour-capable. Deepgram's pre-recorded API accepts up to
   2 GB and has no audio-duration ceiling, but Scriber's current synchronous
   `/v1/listen` request is not five-hour-verified against the provider's request
   processing window. Soniox is capped at exactly 300 minutes; Gladia
   pre-recorded at 135 minutes and the configured Voxtral Mini Transcribe 2
   (`2602`) at three hours. The older `2507` or an unknown Mistral override is
   conservatively limited to 30 minutes. Other whole-track routes remain usable
   for shorter Meetings but never receive a false green long-session state.
   Import probing and finalizer
   admission reject tracks above these hard limits before encoding/provider
   work, while live capture shows a countdown in the final 30 minutes.
   Cross-track echo removal uses a timeline sweep over overlapping mic/system
   segments rather than comparing every pair, preserving the same overlap and
   similarity rules with bounded long-transcript cost.

Audio format is intentionally tiered rather than conflated with model input:

- LocalVQE v1.3, Silero, Smart Turn, live STT, and the durable capture boundary consume
  PCM frames. Compression is never inserted into this latency-sensitive branch.
- Recoverable 30-second work chunks remain 16-kHz mono PCM until their two-phase
  publication and the canonical transcript commit are proven durable.
- The retained Meeting recording is `final/playback.opus`. It starts at Meeting
  time zero and combines the clean microphone and system audio when both are
  present. Its manifest distinguishes mixed audio, microphone-only capture and
  system-only capture or import. Transcript playback, citation seeks and audio
  export use that same recording.
- Finalization prepares the microphone and system sources side by side, or in
  turn when less than 4 GiB are free. For each source it concatenates a
  task-scoped PCM WAV, hashes its canonical decoded samples, encodes a
  `*.work.flac`, decodes that FLAC again to prove sample-count and PCM-hash
  equality, and removes the full WAV. This bounds the normal peak to checkpoint
  chunks, compressed working tracks, and one full-length PCM copy for each
  source being prepared.
- Provider upload derivatives are created from the verified working FLAC.
  Optional WAV-only consumers such as local voice embeddings receive one
  job-scoped decoded WAV per track and delete it in a `finally` boundary. A
  failed FLAC encode keeps the source WAV for retry and never replaces a prior
  verified working track with a partial file.
- Once the canonical transcript and the `ready` state have committed,
  maintenance verifies the Opus file, its digest, source coverage and duration
  before retiring capture WAVs, working FLACs and legacy multitrack or isolated
  playback assets. A failed or interrupted finalization keeps its recovery
  sources. Cleanup can resume after an interruption.
- Full retranscription uses the retained Opus recording. Its padded duration is
  the provider input duration. A combined recording yields a single `mixed`
  source, while a single-input recording retains its physical source. Older
  recordings can still use their verified Matroska/FLAC archive. Each legacy
  stream carries its source, timeline origin, sample count and decoded PCM
  digest for reopening.

Provider transport is separate from both capture and archive. A frozen route
may create a provider-specific, job-scoped lossy upload derivative; notably
Soniox async prefers WebM/Opus over a large WAV upload. The derivative is made
from verified local evidence, recorded as
`webm_opus_task_derivative` in the immutable RouteSnapshot and deleted in a
cancellation-safe provider-release boundary. Meeting finalization applies this policy independently to each missing
track; a recovered track StageResult therefore never repeats either encoding or
the paid provider call. An individual microphone or system call may validly
return no speech; that track contributes no synthetic segment when another
canonical track has usable units. Finalization still fails if every available
canonical track is empty, a provider request raises, or returned text cannot be
normalized into usable segments. Surviving units retain their original source
and Meeting-clock intervals. Speaker diarization is requested independently on
both canonical tracks because several in-room participants may share one
microphone while remote participants share the system track. A single-speaker
microphone result is projected as `You`; multiple provider-native or local
speaker identities remain distinct.

Local speaker separation is a second immutable evidence layer rather than a
mutation of the provider result. `transcription_track_derivations` binds the
derived units to the exact parent track StageResult, frozen route/worker
manifest, and a canonical SHA-256 payload. A retry reuses the validated
derivation without rerunning ONNX; canonical artifact inputs retain both the
provider track result and its `track_derivation` provenance.

The storage budget is explicit: 16-kHz, signed-16-bit mono PCM is 115.2 MB per
hour per track (decimal), so raw mic + clean mic + system peak at 345.6 MB/hour
before temporary finalization copies. A 64-kbit/s Opus mix is about 28.8 MB/hour.
The Meeting capability response treats six GiB of currently free
runtime-volume space as the five-hour readiness floor and also reports an
estimated capture duration after reserving two GiB for finalization. This is a
preflight guardrail, not a retention-size promise. It becomes a green five-hour
state only when the selected final STT route is also explicitly verified for
18,000-second input. Release soak evidence records both steady-state and peak
bytes.
   Capability routing prefers native batch diarization. When the selected STT
   model has no speaker attribution, File, YouTube audio, Meeting finalization,
   and imported meeting recordings share one optional Sherpa-ONNX 1.13.3
   fallback. Pyannote 3.0 INT8 segmentation, 3D-Speaker embeddings, and native
   clustering produce local speaker turns which are aligned to exact provider
   word timestamps. Without word timestamps, text is distributed over the real
   speech intervals. The static Rust worker is a signed backend resource; only
   the checksum-pinned models and their notices live below
   `SCRIBER_DATA_DIR/models`. PyTorch, Torchaudio, TorchCodec, Lightning, and
   Pyannote's Python runtime remain outside the standard sidecar.
   `POST /api/meetings/import` validates the chosen profile and uploaded media,
   preserves the source as `original-*`, creates a durable 16-kHz mono system
   track, and enters this same canonical finalization path. The frontend exposes
   file metadata, profile, native-versus-local speaker routing, upload progress,
   preparation progress, and cancellation before navigating directly into the
   new workspace. Imports therefore receive the same meeting search, playback,
   analysis, exports, retry recovery, and email output as captured meetings.
   Interrupted capture phases can resume into fresh capture and optional STT
   sessions while retaining the prior hashed device selection and recording one
   explicit `crash-recovery` gap. A process exit during `stopping` or
   `finalizing` becomes `finalization_failed` instead, so the UI retries from
   saved audio and never offers to append new capture to a stopped meeting.
   `endedAt` records the capture end, never the processing completion time.
   Successful Stop captures this boundary before recorder/provider draining;
   finalization, analysis, retries, and recovery preserve it. Only an actual
   transition back to recording clears it so the next Stop records a new end.
   A completed Meeting in either `ready` or `analysis_failed` may be processed
   again from retained evidence. Speaker-only refresh verifies an Opus recording
   attributable to the microphone or system source, checks its SHA-256, reruns
   local Voice Library matching, and swaps the identity observations atomically.
   The same source requirement applies when creating a missing Voice Library
   preview from Meeting audio. Microphone segments may use the deterministic microphone-speaker
   identity even when a provider did not emit a speaker id; system segments are
   eligible only when diarization produced a nonempty speaker id. Full
   retranscription freezes the provider and model currently selected in
   Settings, reopens the verified mix or a legacy FLAC archive, and preserves the old
   canonical transcript until the new artifact commits. If the process exits
   after that artifact commit but before the Meeting projection, retry projects
   the already-paid artifact instead of calling the provider again. Recovery
   reuses partial or recoverable attempts only when workload, source
   track, provider, model, and language match the frozen reprocess route. A
   provider switch changes the frozen provider/model pair atomically; rollback
   restores both, and model-specific duration checks read that same pair.
   Temporary decoded Voice-matching WAVs live only under the bounded runtime temp area,
   are removed in `finally`, and crash leftovers are cleared on next startup.
   The Process again
   dialog reports each mode independently when retained audio, credentials,
   duration support, or the local Voice model is unavailable.
   Meeting Technical details are evidence-driven rather than inferred from the
   current Settings. Pyannote/Sherpa-ONNX is reported only from a persisted
   local diarization derivation, native diarization only from parsed provider
   speaker evidence, Silero only from the VAD evidence used for that Meeting,
   and Smart Turn V3 from the completed live-session snapshot including its
   bounded analysis and failure counts. Older Meetings without versioned
   evidence say that the component was not recorded instead of guessing.
5. The canonical transcript is immutable input to versioned MeetingAnalysisV1
   output. Notes, speaker renames, action-item edits, cited chat, exports, and
   webhook delivery are separate durable work objects. The Meeting title is a
   mutable workspace field: `PATCH /api/meetings/{id}` updates both the Meeting
   row and its compatibility transcript projection, then publishes the normal
   Meeting state event. Automatic action-item owners retain an optional durable
   speaker id. The analysis prompt asks for the exact transcript speaker label,
   which the store resolves only when it identifies one speaker unambiguously;
   their displayed owner is then projected from the speaker's current
   name so a later speaker rename reaches every linked task, while unmatched
   free-text owners remain valid. Analysis stays on a
   single request only when the prompt is at most 48,000 characters and the
   Meeting is at most 60 minutes. Longer Meetings map stable, timestamped chunks
   capped at 30,000 characters and 30 minutes with concurrency two, then reduce
   those validated evidence objects hierarchically with fan-in three. Map and
   reduce results are persisted by algorithm/schema/model/chunk digest, so retry
   regenerates only a changed or malformed branch. Schema repair is scoped to
   that branch. If provider reduction times out or remains length-truncated after
   its larger-budget retry, the run stops further paid reducer calls and merges
   only already schema/citation-validated maps locally. Both provider and local
   paths enforce the same bounded output contract before the final deterministic
   merge preserves cited segment ids and derives chapter times from canonical
   timestamps. Meeting analysis uses a context-local 900-second request budget
   by default (`SCRIBER_MEETING_ANALYSIS_TIMEOUT_SEC`), including nested
   provider retries. The ordinary summary budget remains 240 seconds and is not
   widened for File, YouTube, chat, or other text generation.
   Every REST and live WebSocket segment carries `startMs`, `endMs`, and the
   derived `durationMs`. Transcript timestamps always seek the
   complete playback-mix asset. An AI citation shows its passage in the transcript
   without starting playback. Offsets at or above one
   hour render as unambiguous `H:MM:SS`; each row exposes start, end, and duration
   while retaining click-to-seek. Analysis citations render as the
   canonical start offset instead of exposing internal segment ids. Citations of one
   entry that share an offset add their stable alphabetical label. Anonymous technical speaker ids similarly render as
   localized `Speaker A`, `Speaker B`, and so on until the user assigns a name.
   Speaker-identification previews expand short
   utterances with surrounding mix context to a five-to-eight-second window.
   The Meeting view offers immediate speaker/text filtering; the token-protected `/search` endpoint uses FTS5 with
   chronological neighboring segments and falls back to the live revision until
   a canonical transcript exists.
   JSON and Markdown exports preserve the normalized workspace directly. PDF
   and DOCX receive separate structured summary and timestamped-transcript
   render inputs, avoiding duplicate document headers. Email preview and RFC
   822 `.eml` drafts reuse the same summary template, populate valid unique
   Outlook participant addresses, and support body-only, Markdown, PDF, or DOCX
   attachment modes without claiming that a missing attachment exists. Drafts
   use SMTP CRLF plus `X-Unsent: 1`, so Outlook opens an editable draft and
   retains the selected MIME attachment. Email and document labels follow
   conservative transcript-language evidence first, with analysis output,
   Meeting, and configuration fallbacks for short or language-neutral text.
   The Save or share surface also exports the finalized 64-kbit/s Opus playback
   mix. Tauri streams this authenticated, allowlisted local response directly
   to the native Save As destination with an atomic replace, avoiding the
   64-MiB WebView/IPC byte-array boundary for long Meetings. Other Tauri
   exports use the same native Save As dialog and atomic replacement;
   the resulting Open file/Open folder actions accept only a bounded,
   process-local opaque registry token, never a path supplied by the WebView.
   Transcript and Meeting downloads use authenticated requests in
   `lib/document-export.ts`. Browser builds download a blob. Tauri passes
   document bytes to native Save As after checking the 64 MiB limit.
   Transcript and Meeting filenames come from the exposed UTF-8
   `Content-Disposition` header. `attachment_filename_stem` keeps the title and
   replaces only characters that Windows rejects. Summary-only downloads have a localized suffix. Document labels
   follow the requested locale, and transcript dates use the recorded creation
   timestamp when available. Legacy rows retain their stored date, with known
   relative labels localized for German.
   The standard-library renderer in `src/export.py` builds PDF and DOCX
   documents offline, including summary-only PDFs and Meeting email attachments.
   Both route families share one `_DocumentExportGate` in `src/web_api_helpers.py`
   that runs one render at a time off the event loop. The `export/document`
   endpoints remain separate versioned JSON reads. Stored HTML summaries are
   converted to the renderer's Markdown subset before layout.
   PDF uses standard Helvetica and Courier faces with WinAnsi encoding. It
   composes accents, normalizes typographic spacing and hyphens and omits
   invisible format characters such as zero-width spaces. When a
   visible character remains unsupported, the route returns HTTP 422 with
   `pdf_unsupported_characters` before any download or email draft is created.
   The app suggests DOCX or, for a standalone summary, copying its text.
   DOCX preserves Unicode in its XML. No export silently switches formats.
6. Optional speaker recognition is local and opt-in. The pinned WeSpeaker ONNX
   model is downloaded after installation, hash-verified before first use, and
   never included in transcript/export payloads. Settings can enroll a named
   speaker through the shared Rust/WASAPI microphone path. The short mono sample
   remains in a bounded memory buffer, is quality-checked, becomes one normalized
   sample centroid from at least two speech-active windows locally, and is then
   cleared without writing or uploading audio. The pinned model has fixed batch
   size one, so each accepted window is inferred separately before its normalized
   embedding enters that centroid. The native start contract must
   confirm mono 16 kHz `pcm_i16_le` before the private frame pipe is consumed.
   The profile stores only a normalized aggregate enrollment
   centroid plus count/effective-weight/resultant-norm/time metadata, never its
   individual samples. The weighted sum is reconstructed only in memory, which
   retains exact order-independent incremental and merge math. Meeting-derived
   observations can refine the
   combined centroid, while deletion, merge, and split preserve the deliberate
   enrollment seed. A durable SQLite enabled gate serializes whole-library
   deletion against late Meeting-finalizer registration, preventing deleted
   voice data from being recreated. The optional model downloads to a unique,
   checksum-verified staging file; promotion and a cross-process post-check use
   the same enabled gate so an in-flight download cannot restore deleted data.
   After finalization, speaker identity resolution is deliberately layered.
   Scriber first proposes unique local Voice Library matches. Each saved
   profile may retain exactly one private, four-second-or-shorter PCM reference
   clip in SQLite; Settings mints a short-lived authenticated playback
   capability so the user can audit whether its saved name matches the voice.
   This reference never participates in matching or leaves local storage and is
   removed with the profile/library. Scriber then assigns the
   microphone track to the connected Outlook account where possible. Only an
   explicit user action may ask the configured LLM about unresolved speakers.
   That request contains opaque speaker/participant ids, participant names, and
   short email-redacted transcript excerpts; Outlook email addresses are never
   included. Calendar names, speaker labels, and transcript excerpts are all
   wrapped as untrusted data rather than instructions, and every LLM proposal
   remains unconfirmed until the user accepts it. A confirmed link updates
   Meeting-local speaker labels but does not silently enroll or alter a reusable
   biometric profile. The same review surface is available without Outlook and
   accepts a free person, team, room, or shared-microphone label. Such a label is
   explicitly Meeting-local: it never renames a Voice Library profile, creates
   an Outlook identity, or enters the export recipient list. If diarization
   produced two durable profiles for one real person, the Meeting surface can
   invoke the existing explicit Voice Library merge. The user chooses the
   identity to keep, confirms the irreversible merge, and Meeting-local manual
   labels remain intact while reusable profile evidence is combined.
7. Outlook Calendar uses public desktop PKCE. Official builds embed the public
   Entra application ID in the Tauri shell, validate it as a canonical non-nil
   GUID, and forward it to the backend worker without logging it. The system
   browser returns through the registered
   `http://localhost:<port>/api/calendar/outlook/callback` loopback shape, whose
   dynamic port follows the supervised backend. The refresh token stays in
   Windows Credential Manager while the backend keeps access tokens in memory
   only. One unclaimed PKCE state is reused while authorization is pending, so
   repeated Connect actions reopen the same browser flow instead of creating
   competing callbacks. A rejected or corrupt refresh credential produces the
   structured `reauthRequired` state: the app stops claiming it is connected,
   clears in-memory access tokens, preserves the last local calendar snapshot,
   and asks the user to reconnect. A verified Disconnect removes that credential and then clears the
   local account, delta cursor, and cached events; immutable event snapshots in
   existing Meetings remain available.
   Sync reads `/me` and retains both `mail` and `userPrincipalName` as account
   aliases. The default calendar uses a paginated Graph `calendarView/delta`
   cursor without unsupported `$select`; additional and accessible shared
   calendars are enumerated and refreshed over the same bounded event window.
   Their bounded metadata and one selected calendar ID are persisted locally.
   The personal default is selected automatically; Settings can choose another
   accessible calendar. Next/current-event detection and daily Meeting views
   filter the cache through that single selection.
   Every response page is staged before events and the final cursor are
   committed atomically. Daily event queries receive local-midnight and
   next-local-midnight boundaries already converted to UTC by the browser. This
   makes 23- and 25-hour DST days correct without bundling Python `tzdata`.
   The Meeting preflight can refresh and list every cached event for that local
   day, select one event with its title, time, location/join link, organizer,
   participant names and addresses, or deliberately select no event. It shows
   refresh freshness and the last sync failure; if a selected event disappears
   after refresh, its link is cleared with an explicit warning while a manually
   edited title is preserved. Nearby automatic suggestions prefer an active
   non-all-day event, then an upcoming event, then a recently ended event, with
   all-day context last. Start
   carries either an explicit `calendarEventId` or explicit `null`; an id is
   resolved only in the authenticated local cache and frozen as an immutable
   Meeting snapshot. Later calendar edits, syncs, account disconnects, and LLM
   suggestions cannot rewrite that evidence.
   Email previews and exports derive recipients only from the frozen event,
   independently of speaker suggestions and confirmed mappings. Address
   validation and deduplication exclude the connected user's `mail`/UPN
   aliases, declined invitees, and room/resource attendees.
   Paid LLM speaker suggestions remain client-ephemeral until confirmation.
   Confirming one assignment patches that speaker only so unresolved suggestions
   remain available without a duplicate provider request.

### Durable Meeting import protocol

Meeting import uses a durable job rather than keeping one multipart handler
alive through upload, ffmpeg, persistence, and finalizer scheduling.

```text
created -> receiving -> received -> probing -> preparing -> waiting_for_workspace
        -> committing -> finalizing -> completed
created..waiting_for_workspace -> cancel_requested -> canceled
any processing state -> failed
failed(with Meeting id) -> finalizing (explicit Meeting retry only)
```

`meeting_import_jobs` stores an opaque import id, state, sanitized display name,
expected/received bytes, source SHA-256, relative staging path, selected profile
snapshot, optional Meeting id, durable cancel flag, redacted error code/message,
and timestamps. It never stores an absolute path. The source body is streamed to
`meeting-imports/<id>/source.part`; completion fsyncs the file, atomically
renames it to `source.<ext>`, and only then persists `received` as the durable
commit marker. Probe and normalization write new
`.part` files and use the same commit rule.
Fsync, state settlement, progress publication, and staging cleanup are repeated-
cancellation barriers: a second `Task.cancel()` cannot return the handler while
their thread still owns a file or SQLite mutation. A failed status read after
`mark_received` is not evidence that the commit failed. Cleanup removes the
source only when pre-commit ownership is confirmed; uncertain post-commit state
retains it for the durable job/recovery path.

`waiting_for_workspace -> committing` allocates and persists the final Meeting
UUID before the Meeting row is inserted or either artifact is moved. That UUID
is the recovery manifest: a restart reuses it, accepts either the staging or
the deterministic `meetings/<meetingId>/import` directory, verifies both sizes
and hashes, and idempotently recreates the chunk/finalization handoff. It never
creates a replacement Meeting for the same claimed import.

The REST contract is deliberately small:

- `POST /api/meeting-imports` accepts filename, byte size, title, language,
  profile id and an optional `expectedFinalProvider` for compatibility with
  older clients. The desktop client waits for pending provider and credential
  saves and a fresh profile before confirmation. It sends the displayed final
  provider as a precondition. The server compares it with the provider frozen
  for the job before creating any record. A mismatch returns `409` with
  `code: meeting_import_provider_changed` and no upload URL. After a definite
  rejection, retain the file and title locally, refresh the profile and require
  a new explicit confirmation. Success returns `201` with the import id and
  upload URL. Never replay a POST or PUT automatically after a lost response.
- `PUT /api/meeting-imports/{id}/content` streams only the binary body. This
  removes multipart field-order ambiguity. Exactly one PUT may claim a
  `created` job; neither an interrupted nor a committed upload can be
  overwritten in place.
- `GET /api/meeting-imports/{id}` returns the durable phase and bounded progress.
- `GET /api/meeting-imports` returns active and recent failed imports so the
  Meetings tab can reconstruct progress, retry/cancel actions, and Meeting links
  after a WebView or application restart. Browser-local import ids are never the
  recovery source of truth. The collection omits staging paths, hashes, probes,
  and provider snapshots. A lost upload response invalidates this collection but
  never implicitly deletes the accepted server job.
- `DELETE /api/meeting-imports/{id}` durably requests cancellation only before
  the workspace claim and returns after upload/ffmpeg work has exited. From
  `committing` onward it returns `409` plus `meetingId`; the Meeting workspace
  owns the artifacts and its explicit retry/discard lifecycle applies. Ignore a
  late upload success or failure for a canceled id, including after a new file
  has been selected.

WebSocket `meeting_import_progress` carries `apiVersion`, import id, phase,
progress in `[0,1]`, received/expected bytes, optional Meeting id, and a bounded
status label. It carries no file path or transcript text. Startup recovery
removes stale uncommitted `.part` files, requeues `received` through `committing`
jobs idempotently, reconciles `committing` jobs via their manifest/Meeting id,
and honors `cancel_requested` before doing more work. Failed and canceled work
has its owned staging directory removed only after its task barrier exits.

Import origin is first-class. Imported media uses `origin=imported` and does not
fabricate `consentConfirmed=true`; that field describes capture-time consent
only. The normalized Meeting owns the original source and 16-kHz work track
after commit, and its normal audio-retention policy removes both.

### Isolated Rust diarization worker contract

`scriber-diarization-sidecar` is a separate static Rust executable, not linked
into the capture sidecar or shell process. The executable is built and shipped
as a versioned resource of the signed Scriber installer/updater. Only its large
models and model licenses are an optional post-install component. This keeps
executable trust, rollback, antivirus reputation, and application compatibility
on the normal release channel instead of inventing a second remote executable
channel.

The signed package maps the staged backend resource tree into the installed
backend directory. The frozen-runtime allowlist therefore contains exactly
`tools/diarization/scriber-diarization-sidecar.exe` below that backend root. A
signed-build manifest beside it pins filename,
size, SHA-256, worker/protocol version, Sherpa version, and static link mode.
`build_tauri_backend_sidecar.ps1` builds the locked standalone crate with the
pinned Sherpa 1.13.3 static-MT archive, writes that manifest, and stages exactly
the EXE plus manifest under backend `tools/diarization`. The executable cache
(`build/rust-diarization-sidecar-cache`) and verified upstream archive cache
(`build/sherpa-onnx-archive-cache`) are independent from the Python backend,
Tauri Rust, and live-audio caches. The base-package smoke rechecks the manifest
digest and size, `--version`, `--self-test`, the PE import table, and absence of
both optional ONNX models.
The optional data-directory component uses schema 2 and pins that worker digest
plus both models and every license/provenance file. Status verification and
hashing run on a worker thread and are cached by file identity; ordinary REST
status reads never synchronously rehash models on the aiohttp loop. Development
discovery is limited to the separate native crate's Cargo target or an explicit
source-checkout-only executable override.

Its stdin request is:

```json
{
  "schemaVersion": 1,
  "jobId": "opaque-id",
  "audioPath": "validated-local-wav",
  "segmentationModelPath": "validated-local-onnx",
  "embeddingModelPath": "validated-local-onnx",
  "clustering": {"numSpeakers": null, "threshold": 0.9},
  "limits": {"maxDurationMs": 7200000, "maxResidentBytes": 1073741824}
}
```

Paths are accepted only after the parent canonicalizes them below the component
or job roots. Stdout contains exactly one bounded JSON result with engine/model
versions, sample rate, duration, speaker count, and sorted
`{startMs,endMs,speaker}` turns. Stderr is diagnostic metadata only and must not
contain paths or transcript text. `--version` and `--self-test` do not load user
audio. The process assigns itself to a Windows Job Object with the requested
memory ceiling; the parent also enforces timeout and kill-on-shutdown.

The worker protocol has a hard defense-in-depth ceiling of two hours of 16-kHz
mono PCM and 1 GiB resident memory. Initial product eligibility for local
fallback is more conservative: 60 minutes until a real 60-minute multilingual,
multi-speaker soak proves memory, runtime, and cluster quality. Longer inputs
continue transcription but must use native provider diarization or visibly omit
local speaker separation. Future windowing requires global embedding clustering;
per-window speaker numbers must never be concatenated as global identities.

Profiles may carry an optional explicit `expectedSpeakerCount`. It is never
inferred automatically from Outlook attendees because invitees and actual
speakers are not equivalent. The clustering threshold remains an internal,
pinned value (`0.9`) rather than an end-user tuning control until a representative
corpus justifies another default.

The pinned ERes2Net model card declares training on approximately 10,000
speakers of 16-kHz Chinese audio. This is provenance, not proof of quality for
every language or a legal conclusion. Release promotion therefore requires a
held-out multilingual matrix covering German, English, mixed German/English,
varied accents and pitch ranges, and overlapping speech.

Every canonical transcript segment exposes `alignmentQuality` with one of:

- `exact_word`: words were aligned against local turns using provider word
  timestamps;
- `provider_segment`: a real provider time interval was assigned as one unit;
- `estimated`: text was apportioned without token-level evidence.

UI, exports, and API responses preserve this field. `estimated` timing is
visibly disclosed and is never advertised as word-accurate. Provider capability
flags are enabled only when an adapter parser and fixture prove the exact payload
shape; provider marketing support by itself is insufficient.

Capabilities are only preflight/request hints. The post-response authority is a
normalized transcription-evidence envelope containing provider, exact model,
requested response shape, parser version, canonical timed units, and explicit
facts for word timing and speaker attribution. Native diarization is considered
successful only when that active parser produces real speaker-labelled
intervals. A declared provider capability must never suppress local fallback
when the returned payload lacks that evidence.

### Canonical transcript artifact contract

File, YouTube audio, timed YouTube captions, captured Meetings, and imported
Meetings must converge on one durable transcript pipeline:

```text
RoutePlan -> immutable RouteSnapshot -> durable NormalizedStageResult
  -> optional local diarization -> immutable CanonicalTranscriptArtifact
  -> UI / summary / export / compatibility projections
```

`transcripts.content` is a deterministic compatibility rendering, not the
canonical record. The canonical record is an immutable, versioned artifact with
ordered segments. Every segment carries a stable id, source track, start/end in
integer milliseconds, text, speaker key/label, timing origin, speaker origin,
and `exact_word`, `provider_segment`, or `estimated` alignment quality. During
the migration, Meeting canonical segments are projected atomically with the
same ids; new citations bind `{artifactId, segmentId}`.

The enqueue-time route plan freezes user intent and the exact fallback route.
Immediately before provider or caption work, an immutable route snapshot freezes
workload, source track, provider, exact model, transport, language, response
shape, requested timestamp/diarization mode, parser id/version, redacted request
options, and the local worker/model manifest. Settings changes cannot mutate a
running or recovered attempt. API keys, signed source URLs, and clear-text custom
vocabulary never enter public snapshots, logs, or support bundles.

For a registry-backed batch upload, the frozen identity additionally includes
the exact provider route, exact container+codec input format, capability id and
revision, and an explicit verification marker. The durable File/YouTube job
route is first written with unknown source format, then may make exactly one
compare-and-swap refinement to the probed/prepared format, selection mode, and
preparation implementation before network submission. It cannot use that
refinement to switch provider, model, capability, or an already verified
format.

A caption-first YouTube job keeps the exact audio provider plan under
`plannedFallbackRoute`; it does not claim that route was executed. Caption
resolution selects either a caption route or that fallback as the immutable
`executionRoute`, and the job writes a matching `executedRoute` only after the
selected result commits. `JobStore` rejects an executed route that differs from
the selected route. This keeps successful caption jobs from being mislabeled as
billable STT runs while preserving an exact recovery plan when captions fail.

The durable attempt state machine is:

```text
queued -> resolving_source -> source_ready -> transcribing
  -> provider_result_ready -> diarizing? -> canonicalizing
  -> committing -> completed
```

Every transition is a compare-and-swap on the previous state and state version.
The validated normalized provider/caption result is committed before optional
diarization. Recovery from `provider_result_ready` therefore resumes without a
second cloud call. A canonical commit is one `BEGIN IMMEDIATE` transaction: it
checks the expected head generation, writes artifact/segments/inputs, advances
the head by CAS, updates compatibility content, preview, duration, and terminal
status together, and completes the attempt.
A provider StageResult also binds the probed source-media duration for
source-free recovery. Builds predating that evidence fall back to the immutable
unit end time. Startup may promote only a placeholder duration when the exact
completed attempt still owns the exact canonical head and the parent is already
`completed`; it never rewrites content or another terminal winner.
A stale attempt becomes `superseded` and cannot replace a newer artifact.
Artifact begin, provider-stage persistence, canonical commit/FTS projection,
and Meeting track-stage persistence execute as coarse worker-thread phases so
large transcripts do not block aiohttp. Cancellation observes every started
SQLite phase through its actual durable boundary; after a successful commit,
legacy `TranscriptRecord` projection is completed on the event-loop thread.

Route snapshots never persist API keys, signed URLs, bearer material, or plain
custom vocabulary. They persist only a normalized vocabulary digest and safe
shape metadata. Before the first provider call, execution may use the current
private vocabulary only when its digest matches the frozen snapshot; a mismatch
requires a new attempt and snapshot rather than silently changing an existing
request. Once `provider_result_ready` is durable, recovery no longer needs that
private input because it continues from the normalized stage result.

Stable segment ids use a provider-native stable id when available; otherwise
they hash transcript id, source track, start/end, canonical speaker key, and
NFKC/whitespace-normalized text. Only a deterministic chronological occurrence
index resolves collisions. Artifact version is deliberately excluded so
unchanged segments survive re-finalization and citations remain stable.

Timed JSON3 captions use `tStartMs` plus `dDurationMs`; VTT parses every valid
`-->` interval. Caption cues are provider-segment timing evidence and never
audio-speaker evidence. If a selected caption response has no valid timed cues,
YouTube falls back to its frozen audio route. File/YouTube audio is initially
`processing_only`: purge follows task release through `purge_pending -> purged`,
while a durable asset tombstone explains unavailable playback. Maintenance
replays a crash-stranded pending purge using only a runtime-root-contained file
path, then clears that private path in the recovered tombstone. Public source
URLs must never contain absolute local paths.

The additive persistence boundary is `transcription_route_snapshots`,
`transcription_attempts`, `transcription_track_stage_results`,
`transcription_stage_results`,
`canonical_transcript_artifacts`, `canonical_transcript_segments`,
`canonical_transcript_heads`, `canonical_artifact_inputs`, and File/YouTube
`transcript_source_assets`. Legacy history is not fully migrated at startup;
new work dual-writes artifacts plus projections, while legacy plain text receives
only an explicitly `estimated` compatibility view.

The shared implementation lives in `src/transcript_artifacts.py` and
`src/data/transcript_artifact_store.py`. File and YouTube runners pass the
snapshot's exact model/language/private vocabulary values into
`ScriberPipeline.execution_route`, so queued work no longer rereads mutable
global settings during the provider call. The normalized provider StageResult
is durable before optional local diarization begins. Attempt leases are renewed
by heartbeat without incrementing the workflow state version; recovery claims
the latest unleased StageResult for that transcript and skips provider work.
Empty StageResults are terminal invalid evidence rather than recoverable poison.

File ingest freezes an immutable `FileUploadPlan` before it accepts the
multipart body. The plan binds one provider/route, source kind, an optional
raw-ingest byte limit, and the prepared-audio byte limit. Video source bytes
have no fixed size ceiling: the route streams them locally in bounded batches,
extracts/optimizes audio, and checks that audio against the frozen provider
limit before admission. Audio sources retain their raw-ingest limit. Schema-3
evidence represents unbounded video ingest with null bytes/label; old schema-1/2
jobs retain their original exact bounds. The queued job persists that evidence and
rebuilds it after restart without rereading changed Settings. The controller
owns the source from `start_file_transcription` onward. Enqueue uses a
preallocated id equal to the transcript id, so a post-commit exception can read
back and adopt the exact row rather than deleting its source or inserting a
duplicate. The single resume lane serializes enqueue-to-adoption, exact
reconciliation, pending scans, cancel settlement, and deletion intent. A
confirmed miss cleans every admission projection; an unreadable exact state
retains the source, parent, mapping, and bounded retry marker, and that row is
excluded from ordinary pending scans. Cancellation before enqueue waits for all
file workers then cleans; cancellation after commit finishes in-process adoption
and exactly-once scheduling before propagating. YouTube uses the same ownership
barrier even though it has no local upload source at that point.

The frontend File queue owns at most two simultaneous upload/preparation
requests. New selections append to that queue while existing requests run, and
each selection resolves with its own successes/failures. The queue survives
route changes; admission refreshes history per file and keeps the picker open
instead of navigating automatically. Each file has a contained progress bar:
measured percent during upload, indeterminate progress during audio preparation.
Provider transcription jobs keep their independent durable backend scheduling.
AppLayout routes mouse side buttons, browser navigation keys, and Alt+arrows
through the browser History API, including forward traversal, without replacing
the route history or reloading the app.

Terminal File/YouTube settlement is one restart-safe state machine. The complete
persisted parent is authoritative. It is committed first, then the exact job is
moved to the matching terminal state with `terminal_projection_pending = 1` in
the same job-store transaction. Failed or stopped work may use that flagged job
state as a durable no-replay intent while its parent CAS is unavailable;
completed content is never reconstructed from job metadata. Cleanup releases an
owned File source only after the durable states agree and clears the pending flag
last. A CAS loser loads the authoritative parent instead of projecting stale
runtime fields. Startup drains flagged rows with a fair `(created_at, id)` keyset
cursor and bounded backoff, and schema migration arms legacy terminal rows for
the same recovery. If both durable cancellation writes are unavailable, the API
returns a fixed redacted 503 and excludes the job from provider scheduling.
Deletion persists a `Deleting` parent while holding the resume lane, then removes
the job row, owned source, and transcript parent in that order. The startup orphan
sweep resumes the same durable intent after every crash window, so neither a
queued worker nor deleted source can be resurrected.

Meeting finalization checkpoints each microphone/system provider response in
`transcription_track_stage_results` before starting the next track. A retry
claims the partial attempt and invokes only missing tracks, then materializes one
aggregate StageResult and CanonicalArtifact. Its stable artifact segment ids are
projected unchanged into `meeting_segments`, so cited analysis, Meeting search,
global transcript FTS, and playback links share identity. Local diarization may
be rerun from the normalized recovered track intervals; it never requires a
second cloud request. The final compatibility transcript is rendered only by
ArtifactStore; Meeting analysis updates summary state without rewriting content.
The Meeting-specific artifact lease lasts 30 minutes and is renewed every five
minutes with bounded retry and cancellation-safe cleanup, so a legitimate
five-hour provider job cannot be taken over merely because one request outlives
the short general workflow cadence.

Ready canonical Meeting segments may be corrected without overwriting their
provider provenance. Each edit or undo appends an immutable
`meeting_segment_edits` row, advances the Meeting-wide transcript edit version,
updates the canonical projection and FTS index in one transaction, and emits a
versioned `meeting_transcript_edited` event. Generated outputs snapshot the edit
version they used; older outputs remain available but are explicitly stale until
the user regenerates them.

Live-preview timing also preserves source-clock gaps. The bounded live STT
queue may drop preview frames under backpressure, while durable capture remains
lossless. Each successfully sent provider-audio span is therefore mapped to its
original Meeting-clock interval. Provider token timestamps are translated
through this piecewise mapping; a single connection-start offset is insufficient
after a drop. Exact discontinuities map token starts to the right span and token
ends to the left span. The spans are coalesced while clocks remain contiguous,
so normal long meetings do not accumulate one mapping row per audio frame.
Preview shutdown is bounded by one total deadline. Its stop marker is inserted
without waiting for queue capacity; a full best-effort queue may lose one
preview frame so finalization and application shutdown can still cancel the
provider tasks and close the WebSocket. This never affects the durable recorder,
which owns the audio before it enters the preview queue.

### Workflow ownership and admission

Process-local task dictionaries are observability caches, not durable locks.
Every transcription/finalization attempt receives a persisted attempt id,
monotonic state version, lease owner, and bounded lease expiry. State changes
use compare-and-swap on attempt id plus version. A second controller may renew
or take over only an expired lease; a CAS loser exits as `superseded` and must
never mark the winner's job failed. At startup, after interrupted Meetings were
recovered, the leases of unfinished Meeting attempts are released with a version
bump. Their owners are gone, and a retry must find the stored provider results. Analysis and canonical commit retain their
distinct phases so recovery after a canonical transcript never repeats STT.
The persistent File/YouTube job queue uses status-qualified SQL updates for
claims and terminal transitions. Exactly one worker can claim a queued job, and
a late completion cannot overwrite a canceled or failed row; direct
`queued -> completed` reconciliation remains an intentional idempotent path.

Meeting and canonical transcript FTS5 projections bind FTS `rowid` to the
corresponding base-table `rowid`. Versioned migrations rebuild the index and
its triggers atomically, while startup parity checks and delete/update triggers
use rowid instead of scanning unindexed text identifiers. Meeting detail reads
hold one explicit WAL read transaction until every constituent row set has
been captured, then decode JSON and assemble the response after releasing the
snapshot.

The current finalization/analysis checkpoint is stored on the Meeting row and
returned as nullable `processingProgress` by list, active, and detail responses.
The backend persists a checkpoint before broadcasting it; route remounts hydrate
from REST/cache, stale callbacks cannot cross state boundaries, and retry or
terminal transitions clear the prior run. An active state without a checkpoint
is rendered as indeterminate work rather than `0%`.

Task creation uses reservation gates even within one process: reserve the
meeting task slot synchronously, commit the corresponding durable state, then
open the gate. Cancellation before gate-open must either roll the state back or
let the matching reserved worker own it; an open `finalizing`/`analyzing` state
without an owner is forbidden. Done callbacks remove a task only when the map
still points to that exact task. Meeting Stop reserves its closed finalizer gate
before native capture or recorder shutdown begins; a reservation conflict leaves
the recording and its admission claim untouched. After shutdown, the handler
commits `finalizing`, opens the gate, and only then delivers a pending request
cancellation.
The complete Stop settlement has a supervised owner even if the HTTP request
times out. A confirmed SQLite busy/locked failure during capture-end persistence
or audio-claim release retries locally without sending native Stop twice or
starting the provider early. HTTP waiting is bounded to 30 seconds; recovery
continues while the backend is active. Shutdown stops further retry attempts
after the active database call settles, leaving the durable state for startup
recovery. Other settlement failures use `finalization_failed` when persistence
is available; uncertain audio ownership is retained.

A finalizer whose canonical artifact committed before Meeting projection failed
may reuse that exact completed head on retry, including initial finalization.
Recovery compares the frozen route, explicit reprocess generation, and every
track's decoded PCM digest, sample count, duration, and timeline origin. An
intentional new transcription or changed audio must not adopt the older result.

Live Mic, Meeting start/resume/reconnect, Meeting device test, Voice enrollment,
and shutdown share one audio-admission coordinator. The process lock is acquired
before any prewarm or device await, and one SQLite singleton lease records opaque
owner kind/id, controller id, CAS generation, and authoritative UTC expiry. A
15-second heartbeat renews the 60-second lease; an independent monotonic
watchdog still enforces expiry when renewal is disabled or its store worker is
blocked. Lease-only captures begin their generation-bound loss handler ten
seconds before expiry. Two immediate bounded Shell-stop attempts fit inside that
margin; further retries require a successful renewal, so a second controller
cannot acquire while native capture is still unconfirmed. The loss handler stops
the native producer and settles local persistence before SQLite release; an
unknown stop or store-release result retains ownership for retry.
For Live Mic, native Rust-sidecar stop confirmation is carried through the
microphone transport and pipeline independently from provider finalization.
An acknowledged native stop releases the SQLite lease even when later provider,
queue, or text-injection cleanup times out; an unknown native result still
retains the lease and fails closed.

Meeting start, resume, and watchdog failure recovery treat capture cleanup,
matching admission release, and ownership-registry removal as one
repeated-cancellation barrier. In particular, cleanup cancels the registered
watchdog; that cancellation cannot leave a `capture_failed` Meeting renewing
its audio lease and blocking later Live Mic starts. Admission rejection emits
a bounded diagnostic code before the hotkey preview is hidden.
Device-test cleanup likewise settles its tone
task, native producer, probe, active flag, lease, and prewarm state before a
pending cancellation can escape. The Meeting start request is parsed into an
immutable command before admission; JSON booleans and integer identifiers are
type-strict rather than coerced with Python truthiness.

Only a current Meeting claim explicitly marked durable after its `recording`
row commits may ride out a generic renewal-store outage. Pending Meetings,
interrupted resumes before that transition, Live Mic, device tests, and Voice
enrollment remain lease-only. Paused Meetings retain durable ownership by
product policy. Meeting composition commits under its capture setup lock, then
marks the lease durable outside that lock; a concurrent loss can therefore take
the same lock to stop and settle capture instead of deadlocking against the
owner's lifecycle barrier. A same-controller pending-to-Meeting CAS rebinding is
adopted; foreign supersession always invokes the loss handler. An ungraceful
controller death is recovered by expiry rather than process-liveness guessing.
Live Mic claims before pipeline construction and releases before `_is_stopping`
becomes false, so a queued toggle cannot enter between idle publication and
lease release.

Live Mic releases confirmed native capture after EOS and provider-ingress drain,
before waiting for provider final text or polishing. Session-owned finalizers
retain their transcript records and survive caller cancellation. A subsequent
capture can start immediately after that release; its insertion waits on the
previous finalizer, including across several overlapping recordings. Old
callbacks cannot change a newer capture's status, overlay, or audio lease.
An explicit start during native shutdown is cancellable and preserves its raw
or post-processing mode. Shutdown drains all finalizers before closing polishing.

The optional `micAutoStopEnabled` setting creates a session-local Silero
observer before provider processing. `micAutoStopSilenceSeconds` is an integer
from 1 through 10, default 5; the feature defaults off. The observer passes
original audio through unchanged and emits no provider turn boundaries. Both
quiet captured audio and elapsed time must reach the threshold; speech resets
it, and stop/cancel disarms it. Its callback requests the ordinary supervised
Live Mic stop only for the matching active session.

Derived projections share the commit of their source generation. In particular,
an analysis output and its automatic action-item snapshot are one transaction.
Regeneration deletes automatic rows absent from the new generation; explicitly
user-modified rows survive with carried-user provenance rather than masquerading
as current model output. Stable semantic/citation hashes identify regenerated
automatic items even when the model reorders them; semantic/citation matching
retains user text, owner, status, due date, and merged citations without
duplicates. A crash cannot expose a new analysis with old automatic action
items.

## Backend

Podcast subscriptions form a separate domain under `src/podcasts`. `feeds.py`
owns public HTTP/RSS parsing and the cached, rate-limited Apple directory search;
the actual connector DNS results and every redirect must resolve to public
addresses. A client-local `truststore` TLS context validates certificate chains
and hostnames using the system policy, including Windows-managed trust. It does
not replace global SSL behavior or disable certificate checks. `store.py` owns
subscription/episode state in a separate WAL database, including each
subscription's cover URL. Covers reach the webview only through the
authenticated, size- and type-limited local artwork route backed by a bounded
disk cache, never as remote image URLs.

`service.py` supervises three concurrent processors and an independent 30-minute
feed checker, starting after the initial desktop startup window. Each refresh
commits against the subscription generation it fetched, so removing and adding
the same feed invalidates outstanding results. Discovery reads the current
rules and automatic-processing switch in the insertion transaction. Only new
rows can queue automatically. At creation only the newest supported episode
qualifies. Later checks skip publications predating the subscription. Changing
rules or enabling automation never queues the back catalogue.

`rules.py` applies the same checks to new discoveries and the read-only preview
of up to 20 recent local episodes. Exclusions override literal title matches.
Incomplete titles under title rules, missing or malformed RSS durations under
a limit, and uncertain identities require manual processing. RSS durations
cannot guarantee actual length or cap provider costs. Migration
preserves automatic-processing preferences and adds unrestricted rules.
Unreadable rules block new automatic jobs.

Automatic processing requires a nonconflicting GUID distinct from the enclosure
URL. A stable GUID can refresh a signed URL without reprocessing. For URL-only
entries a signature change can renew an unprocessed row with matching metadata,
but never reassign paid results. The feed window holds up to 200 episodes.
Pruning protects listed episodes, jobs, transcripts and downloads. Keep only
the last 800 retired IDs and publication dates per subscription. Returning IDs
remain manual. After overflow or migration of a full legacy catalogue, only
dated episodes newer than the stored cutoff can establish freshness.

Playback proxies the publisher's audio on demand in bounded chunks without
writing a local file or queuing provider work. The
public-only DNS/redirect validation applies to streams too; only a validated
single byte range is forwarded upstream, never browser credentials. The audio
route preserves 200/206/416 and range headers, disables caching and closes the
upstream on completion, disconnect or cancellation. Feed refresh updates media
URLs for completed episodes as well. Legacy audio-only jobs retire at startup.

`processor.py` is the only adapter to existing File admission and Transcript
summary lifecycles. It commits a deterministic transcript identity before
admission, reuses an already committed transcript after restart, and retains the
download while the durable File job owns its separate upload copy. After both
transcription and summary succeed, completion commits before audio cleanup;
cleanup failure or cancellation cannot requeue successful work. Startup and
subsequent downloads reclaim older completed audio only after checking its
saved transcript and summary. Failed/in-progress sources remain retryable, and
summary retries use the existing transcript without requiring audio. Failures do
not create repeated automatic paid attempts. Downloads have a 256-MiB episode
limit, 2-GiB aggregate cache, provider-specific admission limits, and a free-space
reserve. Downloads serialize the capacity check and write; transcription and
summary stages overlap across up to three episodes, with independent durable
identities and active-removal guards. The controller-free `src/api/podcast_routes.py` maps strict bounded
requests onto this domain; the frontend does not own its scheduler.
Rejected and failed Podcast requests emit structured Podcast diagnostics; a
random reference links the response/toast to its console entry. Certificate
failures have an explicit translated message and ERROR entry. Logs retain the
exception type and route template, never feed URLs or exception contents.

Local search matches podcast and episode titles across current subscriptions.
SQLite counts and pages one snapshot, loading full episode rows only for the
requested page. The transcript filter checks completed, non-deleting File
records in a read-only attachment without fetching their contents. A reserved
attempt ID alone is insufficient. Search never consumes New markers.

Episode listening state is durable in the same store. `seen_at` records that a
visible list showed the episode. Only feed refreshes after subscribing
create unseen episodes, so neither the initial back catalogue nor an upgraded
library floods the user. `read_at` is set when the transcript is opened from any
entry point, `played_at` when its audio stream starts; a ready episode
without either is unread. The library and each subscription expose
`newCount`, `unreadCount`, and `attentionCount`, the episode list accepts
`?view=unread`, and explicit read/unread, seen, and mark-all routes are strict
and bounded. One refresh pass publishes a single versioned
`podcast_episodes_discovered` event, and every completed transcription publishes
`podcast_episode_ready`; their bounded title fields go only to the authenticated
WebSocket and never into logs. A failed notification never affects refresh or
processing. The app-global `PodcastNotificationBridge` turns them into
deduplicated toasts that open the podcast or transcript, and the Podcasts tab
shows the deduplicated attention count with a separate new/open breakdown.
The New count opens a matching subscription. Unread opens ready episodes
across subscriptions. Episode rows show read and played markers independently.
Displaying a list never sets either consumption marker.

Diagnostic collection and writing have separate owners. `operation_diagnostics`
times authenticated mutations using registered route templates, never concrete
path parameters, request bodies, query strings, or exception messages. HTTP
completion is distinct from background processing stages. `debug_logs.py`
provides a bounded redacted snapshot cache; `runtime-diagnostics.ts` owns frontend
workflow classification, indexed search, and distinct latency samples.
Live Mic error events retain bounded code-only exception stacks and causes,
native start wait/timeout measurements, frame counters, and prewarm/stop state.
The projection never retains exception content, frame locals, device identities,
or absolute paths. Collecting it cannot block error delivery or cleanup. Native
microphone startup errors have their own public identity and do not penalize the
selected STT provider's circuit.
`diagnostic_preferences.py` synchronizes a persisted logging preference with the
native shell and Python, behind settings serialization and a cancellation
barrier. The native owner closes its write gate and continues draining child
pipes; Python removes its sinks and drains admitted optional metric writes.
The preference changes neither transcript persistence nor durable job state.
File and Podcast lifecycle events carry opaque correlation IDs through admission,
queueing, provider work, retries, resume, cancellation, completion and cleanup.
User-visible failures retain a copyable reference. Progress diagnostics are
bounded milestones; raw filenames, feed URLs, provider response bodies and
transcript text do not belong in these events. Provider errors retain safe
status/cause metadata instead of arbitrary exception text.

Python's two primary logs rotate at 5 MiB with three retained archives each;
native backend, shell and crash logs use the same threshold and archive count.
When Windows readers block rotation, bounded append preserves new records up to
twice the normal limit. Further writes are counted rather than growing files
without bound; one safe notice and a recovery summary report degraded logging.
Python records larger than the normal limit are omitted and counted. File-sink
I/O errors never trigger Loguru's raw-record stderr dump. Existing oversized
logs remain intact until normal archive eviction. Debug, support and clear-state
fingerprint readers share deletion on Windows, so internal inspection does not
block rotation. Clear boundaries follow rotated file contents. Support
bundles select recent bounded tails and decode structured logs through the
public allowlist. Historical plain-text logs still rely on pattern redaction;
that is not a guarantee that arbitrary old transcript text or third-party SDK
messages can be recognized and removed.

Frequent health polls use a narrow live status projection with no filesystem or
feature-inventory work. Transcript and summary persistence synchronize FTS through
the indexed parent ID and shared rowid, avoiding an unindexed FTS-content scan;
startup retains the authoritative legacy rowid repair.

Python's automatic text-insertion owner first offers an exact focused classic
Office editor to `office_text_insert.py`. NativeOM comes from its `_WwG` HWND,
with matching process/target checks, UTF-16-correct BSTR allocation, and bounded
COM cancellation. For a verified Chromium or Electron window, automatic Live
Mic uses bounded character messages to the captured host. This avoids
disclosing speech to a Chromium worker with no identifiable clipboard HWND.
The [desktop contract](contracts/desktop-and-api.md) specifies how focus,
line breaks and partial writes are handled. Neither direct route retries
an uncertain write through the clipboard. For verified standard
Edit consumers, `windows_clipboard_lease.py` owns delayed rendering and confirmed
read completion before restoring the bounded original formats. Unknown readers
retain the conservative fallback, and newer user copies always win.

Key modules:

- `src/web_api.py`: aiohttp application composition, controller state, jobs,
  settings, and explicit dev/test frontend fallback.
- `src/runtime/audio_admission.py`: the single owner of this process's native
  audio lease. Only one capture may hold the device, and the exclusion is
  durable and cross-process. The owner serializes every lifecycle mutation,
  retains uncertain releases, converts the store expiry to monotonic stop and
  expiry deadlines, and supervises one heartbeat plus one watchdog. Per-capture
  loss handlers confirm native/persistence cleanup before release. Only an
  explicitly marked durable Meeting tolerates generic renewal-store failure;
  every lease-only capture fails closed before expiry. Same-controller Meeting
  rebinding is adopted and a foreign generation is a loss. Cancellation waits
  for committed acquire/transfer/release workers, while `close()` seals new
  lifecycle admission and synchronizes existing mutations before cleanup. Its
  `task_drain_timeout_seconds` bounds only the final supervisor drain: native
  stop and store release are deliberate ownership barriers. The claim remains
  on the controller behind owner accessors as a narrow storage-migration seam;
  heartbeat, watchdog, loss, and retry state do not.
- `src/api/runtime_routes.py`, `src/api/onnx_routes.py`,
  `src/api/youtube_routes.py`, `src/api/transcript_routes.py`,
  `src/api/settings_routes.py`, `src/api/local_polishing_routes.py`,
  `src/api/device_routes.py`, `src/api/outlook_calendar_routes.py`,
  `src/api/meeting_delivery_routes.py`, `src/api/meeting_import_routes.py`,
  `src/api/voice_component_routes.py`, `src/api/file_transcription_routes.py`,
  `src/api/websocket_routes.py`, `src/api/live_mic_routes.py`,
  `src/api/meeting_capture_routes.py`, `src/api/meeting_workspace_routes.py`,
  `src/api/meeting_processing_routes.py`, `src/api/meeting_artifact_routes.py`,
  `src/api/meeting_catalog_routes.py`, and
  `src/api/meeting_readiness_routes.py`:
  module-level handlers for the extracted Runtime, ONNX, YouTube, Transcript,
  Settings, Local Polishing, Device, Outlook Calendar, Meeting Delivery,
  Meeting Import, Voice Component, File Transcription, WebSocket, Live Mic,
  Meeting Capture lifecycle, Meeting Workspace, Meeting Processing, Meeting Artifacts,
  Meeting Catalog, and Meeting Device Readiness domains.
  Runtime owns debug logs and support bundles. ONNX
  owns request-local progress scopes: one download cannot drain another,
  admitted progress precedes final state, and aiohttp cleanup seals all active
  scopes before cancellation. Transcript routes hold no transcript state: one
  `transcript_view` read collapses the live-record/durable-row fallback, and
  `summarize_transcript` owns single-flight registration, the pending /
  completed / failed transitions, their durable writes, and the history
  broadcast. The immutable `TranscriptView` and `SummaryOutcome` DTOs belong to
  the route domain and are returned directly by the controller contract, so
  value mutability and return types cannot drift behind a looser structural
  field Protocol. Settings routes stay thin because `update_settings` already
  owns the settings lock, validation, and persistence behind its public
  signature.
  Local Polishing owns a typed failure-code table so each bounded error maps
  onto its own status and public message. Device routes answer the
  Tauri-owned autostart contract explicitly rather than 404. Outlook Calendar
  is controller-free: it depends on the calendar
  collaborator and resolves it per request, so composition still builds with a
  controller that never materializes one. Meeting Import owns the whole durable
  upload protocol -- claiming a receive generation, streaming to staging,
  reporting progress, committing the source atomically, and leaving a
  recoverable state on cancellation, on a duplicate PUT, and on failure. It is
  controller-free for the opposite reason: the
  protocol needs the durable store, the progress broadcast, both task
  registries, and the shutdown flag, which composition supplies as loose
  attributes rather than as a class. Those arrive as an immutable
  `MeetingImportDeps` bundle assembled per request, because the store is
  replaced after the app exists and the shutdown flag has to answer for the
  moment cancellation lands rather than for the moment the upload began. Voice
  Component owns the two optional local components -- the Voice Library speaker
  model and the diarization component -- plus profile listing/rename/delete/
  merge/split, short-lived preview capabilities, and native enrollment. The
  model/profile mutation locks and download lock are per-application state in
  that domain rather than controller attributes, so deletion, enrollment, and
  install promotion share one order. With them it owns the biometric opt-in.
  That consent flag is durable and cross-process, so it can be withdrawn from
  another Scriber window while a download is mid-flight; every operation that
  can create, rename, or associate biometric data re-checks it after any step
  that could outlive the request and deletes what it just installed if consent
  is gone. Status and collection reads combine local and durable consent.
  Preview reads/saves check the gate before and after blob work and never return
  PCM when the store result is unknown. Enrollment, rename, merge, and split
  check the gate inside the same `BEGIN IMMEDIATE` transaction as their writes,
  so an opt-out in another process cannot be undone by a late mutation.
  Individual-profile and whole-library deletion remain available after opt-out
  because they only erase biometric data; a failed deletion still maps to a
  redacted 503. Status and collection report disabled consent without profile
  data, other gated public operations map it to 409, and unknown persistence
  maps to a redacted 503. Its two
  dependency providers are deliberately
  separate: the Voice Library routes and the diarization routes share no
  collaborator, so one bundle would make reading the model's status fail on a
  composition that never built a diarizer. Voice is therefore the third
  controller-free domain. Enrollment has a separately resolved admission
  collaborator. It is the only adapter allowed to combine
  the `AudioAdmissionOwner` with Live Mic/Meeting/device-test conflicts,
  prewarm, global active state, and state broadcasts; the route keeps native
  capture, quality, privacy, and persistence behaviour inside the Voice domain.
  Controller-backed modules keep narrow structural ports beside their handlers;
  controller-free domains keep collaborator interfaces/providers there instead.
  Each route test pins the real adapter contract or the exact wiring and lazy
  resolution boundary. Shared reflection support contains mechanics only and
  does not form a port catalogue.
- WebSocket owns the authenticated connection lifecycle after middleware:
  browser-origin validation, registration, initial state delivery, the small
  ping/pong keepalive contract, and unconditional removal. Its route-local port
  exposes only `add_client`, `remove_client`, `send_client_text`, and
  `get_state`; connection storage and send serialization remain controller
  concerns.
- Live Mic owns the six authenticated start, stop, stop-request, and toggle
  transport paths. It parses the benchmark-only native marker into one
  immutable command, maps one route-owned outcome, and depends on an exact
  four-method controller port. The controller retains microphone, pipeline,
  task, duplicate-toggle, provider-error, and audio-admission ownership.
  Installed provider replay is a separate exact activation collaborator so
  benchmark state does not leak into the normal controller port.
- File Transcription owns the full pre-queue ingest lifecycle: multipart
  parsing, Windows-safe naming, bounded off-loop writes, ffmpeg extraction and
  compression, workspace cleanup, and the one ownership hand-off to the
  durable job controller. Its narrow port exposes the immutable admitted plan,
  a public File workspace root, and `start_file_transcription`; the route never
  reaches through composition to `_downloads_dir`.
  The real-browser File smoke connects the React/Vite page to this production
  `create_app` path and the durable `JobStore`, then stops deliberately at the
  queued-provider boundary; installed Tauri and external provider execution
  remain separate release evidence.
- Meeting Capture owns the HTTP input boundary for start, pause, resume, and
  stop. Start rejects unsupported shapes before admission and passes one
  normalized, immutable `MeetingStartCommand`; the other commands pass only a
  Meeting ID through the same four-method controller port. The controller owns
  the audio lease, native shell, recorder, live preview, finalizer reservation,
  repeated-cancellation settlement, and durable state transitions.
- Meeting Workspace owns the collaborative edit boundary: Meeting title,
  transcript search/correction/undo/history, notes, and action-item changes.
  It resolves one immutable dependency bundle per request containing only the
  durable `MeetingStore` collaborator and broadcast callback. It is
  controller-free; composition must not grow one forwarding controller method
  per store operation.
- Meeting Processing owns the HTTP boundary for speaker-identity and full-
  transcript reprocessing, finalization retries, and analysis reruns. The
  route module validates immutable commands and maps one route-owned outcome;
  its three-method controller port deliberately leaves durable task
  reservation, provider/model changes, state transitions, rollback, and worker
  gates with the controller that already owns those lifecycle resources.
- Meeting Artifacts owns authenticated source/mix playback, Meeting exports,
  email previews, and RFC 822 drafts. It is controller-free and resolves one
  immutable dependency bundle per request containing only the exact
  `MeetingStore` reads, public storage root, document renderer, and fallback
  language. Byte-range responses stay private and non-cacheable; attachment
  names pass through the shared safe content-disposition boundary.
- Meeting Catalog owns pagination and revision parsing for list/detail plus the
  two discard transport aliases. Its three-method controller port returns one
  route-owned outcome type. The controller remains the single owner of detail
  enrichment, processing/import admission, the durable `discarded` tombstone,
  and ordered workspace -> transcript -> Meeting cleanup. That settlement is
  protected from repeated request cancellation; maintenance can finish a
  tombstoned discard after a process crash.
- Meeting Device Readiness owns capabilities, redacted capture/render endpoint
  discovery, and the ephemeral device-test HTTP boundary. A strict immutable
  command crosses its three-method controller port. Native-audio admission,
  Shell IPC, level probing, prewarm, lease renewal, and repeated-cancellation
  settlement remain controller-owned; the probe persists and uploads no PCM.
- `src/api/http_security.py` and `src/api/app_keys.py`: shared HTTP/WebSocket
  transport-security policy and identity-stable aiohttp application keys used
  across composition and extracted route modules.
- `src/api/upload_policy.py`: the shared upload-policy module for file
  transcription and Meeting imports. Its interface owns Windows-safe filename
  normalization, the accepted audio/video extensions, and one immutable
  provider-bound `FileUploadLimits` value containing raw-ingest and final-audio
  boundaries with their reviewed public labels; both ingest paths call it
  directly. File video ingest has no raw byte ceiling. The resumable Meeting
  import protocol retains its separate 2 GB original-video admission bound.
- `src/pipeline.py`: STT orchestration, service factory, VAD/analyzer caching,
  mic resolution, direct/async transcription helpers.
- `src/core/provider_audio_formats.py` and `src/audio_prepare.py`: exact
  provider/route/model media capabilities, container+codec probing, and
  compressed file-backed upload preparation.
- `src/microphone.py`: Python boundary for the Rust/WASAPI frame-pipe capture,
  stream lifecycle, channel selection, and audio-level callback throttling.
- `src/mic_prewarm.py`: idle always-on mic prewarm and rolling raw-audio
  prebuffer.
- `src/device_monitor.py`: event-first microphone change detection, native
  Windows endpoint callbacks, sparse polling safety net, PortAudio refresh
  deferral.
- `src/database.py`: SQLite WAL persistence, metadata loading, FTS5 search.
- `src/data/job_store.py`: durable file/YouTube job state.
- `src/data/latency_metrics_store.py`: hot-path metric persistence.
- `src/runtime/media_tools.py`: ffmpeg/ffprobe resolution.
- `src/runtime/provider_http.py`: app-owned, event-loop-bound aiohttp provider
  pool and privacy-safe connection/request timing.
- `src/runtime/cancellation.py`: the boundary module for work an executor
  cannot abandon, used by durable import commits, workspace cleanup, and
  ownership-changing audio startup. It is the counterpart to the supervisor
  below: that module owns the lifetime of work nobody awaits, this one owns
  the boundary of work that must not be left behind.
- `src/runtime/task_supervisor.py`: the common lifecycle module for
  intentionally concurrent asyncio work. Its `spawn`/`submit`/`close` interface
  retains tasks, consumes every result, forwards failures to the loop exception
  handler, reserves worker-thread submissions before scheduling, and seals new
  admission before a bounded drain/cancel. Controller callbacks, ONNX progress,
  Meeting backpressure, and analyzer-cache cleanup use this seam; shutdown
  therefore accounts for work accepted immediately before its barrier and
  never relies on an unowned `create_task()` hidden inside a scheduler callback.
- `src/local_polishing/`: QAD-only artifact catalog and model lifecycle,
  conservative transcript-output safety checks, and the loopback-only bundled
  llama.cpp adapter. The sole public model is downloaded anonymously from an
  immutable revision and every artifact is checked before activation.
- `src/core/`: REST/WebSocket contracts, state machine, circuit breaker, retry
  and provider support types, hot-path tracing, logging helpers.
- `src/native_overlay.py`: backend facade for the Tauri-owned recording overlay
  controlled through private shell IPC.
- `src/meeting_capture.py`, `src/meeting_finalizer.py`: durable meeting chunks,
  canonical provider-timed transcript, retained Opus recording, and final analysis.
- `src/data/meeting_store.py`: normalized meeting workflow, speakers, notes,
  outputs, deliveries, FTS, retention, and recovery state.
- `src/outlook_calendar.py`, `src/speaker_intelligence.py`: optional PKCE/delta
  calendar context and local hash-pinned voice embeddings.

The backend remains the source of truth for recording state, device selection,
provider calls, transcript storage, and job lifecycle.
In installed Tauri builds, the Python sidecar does not embed or serve the
production React asset tree. The only backend static frontend fallback is the
explicit `SCRIBER_FRONTEND_DIST_DIR`/source-checkout path used for dev and
tests.

## Frontend

Key modules:

- `Frontend/client/src/App.tsx` loads the primary Wouter route that opens
  first, then the other tabs (Live Mic, Meetings, YouTube, File, Podcasts,
  Settings) during idle periods once translations and the backend are ready.
  Debug Console and transcript detail follow. The not-found page loads on demand.
- `Frontend/client/src/pages/LiveMic.tsx`: live recording UI on the shared stage,
  durable elapsed-time presentation, retained last-transcript preview, and
  transcript-excerpt history cards.
- `Frontend/client/src/pages/Meetings.tsx`: responsive preflight, durable live
  capture state, long-session readiness, checkpoint freshness, synchronized
  review, analysis, and delivery workspace. Review keeps the virtualized
  transcript primary and places the Meeting Brief/live notes in a companion
  column on wide screens. `meeting-review-timeline.ts` owns deterministic
  active-segment, search/filter, wrap, and marker-position policy;
  `MeetingReviewToolbar` owns the matching controls without taking audio or
  persistence ownership from the page/controller boundaries.
- `Frontend/client/src/pages/Youtube.tsx` separates opening a source from
  starting a job. The paste control reads the clipboard only on request.
  `lib/youtube-source.ts` validates links in results, history and detail.
- `Frontend/client/src/pages/FileTranscribe.tsx` owns file selection and drop,
  rejection feedback and provider-aware limits. The processing queue follows
  the unfiltered query so a history search keeps active jobs in reach.
- `Frontend/client/src/pages/Podcasts.tsx` separates local library search and
  its transcript and unread filters from Apple directory search. Both directory
  and RSS entry default to manual processing in the UI. `PodcastRules` requires
  a preview of the current draft before saving. Automation is a separate choice
  and may send audio and text to providers and incur charges.
- `components/podcasts/PodcastPlayback.tsx` shares one player between the
  library and the matching reader. Filters and page changes keep it mounted.
  Opening either view never starts a stream. Listen offers Resume or Start
  from beginning before mounting audio when a matching bookmark exists.
  `hooks/use-podcast-bookmark.ts` checks the media version, duration (within
  one second) and seekable ranges. If a previously accepted target disappears
  before playback, pause instead of starting at a different position.
- `lib/podcast-bookmarks.ts` keeps up to 100 positions for 90 days in best-effort
  local storage. Store only subscription and episode IDs, media version,
  position, duration and save time. Require seekable tracks of at least one
  minute and skip the first and last ten seconds. Checkpoint every 15 seconds
  during playback and on pause, hide, close or track change. Completion,
  a changed source or confirmed unsubscribe clears the affected position.
  Only a successful `playing` event automatically marks the episode played.
- `Frontend/client/src/components/transcription-history-toolbar.tsx`: shared
  count, search, and list/grid controls for Live Mic, YouTube, and File history.
- `Frontend/client/src/pages/DebugConsole.tsx`: token-protected log viewer,
  redacted post-processing diagnostics, and support bundle export. Desktop
  export uses the native Save As dialog, reports the selected path, and retains
  an opaque capability token for Open file/Open folder/Copy file actions. The
  Windows clipboard action publishes a CF_HDROP file entry from that registry
  path, never a WebView-supplied path; browser builds keep their normal download
  behavior.
- `Frontend/client/src/contexts/WebSocketContext.tsx`: one shared WebSocket.
- `Frontend/client/src/lib/backend.ts`: browser/dev/Tauri backend URL and token
  handling.
- `Frontend/client/src/lib/desktop-updates.ts`: Tauri updater guest API wrapper,
  local update cache, weekly automatic-check policy, per-version dismissal,
  reminder deferral, and release-notes opener. The active install status belongs
  to the pending operation and native cross-window admission, never persistent
  storage. Legacy installing entries recover to available/current using the
  running build version and allow a fresh startup check.
- `Frontend/client/src/lib/api-types.ts`: shared REST-facing types.
- `Frontend/client/src/i18n/`: the German/English interface boundary. English
  source text is the stable catalog key, German translations are split by
  product area, and the literal-key gate rejects missing German entries.

The frontend should not own backend lifecycle decisions. In desktop runtime it
asks Tauri commands for backend access and posts the frontend-ready beacon after
health is proven.
`AppLayout` does not create a nested Wouter router or key-remount the routed
page. It preserves the shell and synchronously swaps primary-tab content, then
resets only the shared scroll container. This avoids a visible blank/Suspense
interval on the first tab visit. Between section switches React Activity
retains the visited Live Mic, File and Debug virtual lists in hidden, inert
panels, disconnecting their effects and subscriptions. The recorder stage
reconnects to the shell's live session. Entering a transcript ends the list
visit so Back restores the specific history entry's scroll and focus target.
Meetings, YouTube, Podcasts and Settings mount per visit to scope notes, URL
handoffs, episode visibility and credential drafts to the current page. The
global podcast player stays mounted. Navigation intent may preload the first
meeting page and podcast episode metadata, without acknowledging episodes.
Transcript details with a summary use the available app viewport as a desktop
reading area. The toolbar takes its actual height, including wrapped titles;
the contents navigation and rounded document cards stay in place while each
open accordion region scrolls internally. Contents links and active-heading
tracking target the summary region. Below 768 px, details retain document
scrolling, including direct summary-heading links.
An HTTP 404 from transcript details or the status endpoint hides the old text
and actions for that ID and stops status polling. A later transient error does
not restore a missing document. A successful fresh detail response can do so.
Installed frontend assets are owned by Tauri through `frontendDist` and are
loaded from the WebView origin (`http://tauri.localhost`), not from the Python
backend loopback server.
Settings model selectors are credential-gated in the UI: cloud STT,
summarization, and live post-processing choices require the matching provider
API key or credential path before selection. Live Mic keeps its primary and
OpenRouter fallback model as independent persisted choices. Missing-credential
prompts open the matching API-key dialog directly instead of forcing users to
scroll.
Local transcription models and the QAD local-polishing model remain selectable
without provider credentials or a Hugging Face account.
Live Mic and the command palette share the recorder settings query. A fresh
Settings read invalidates an older recorder snapshot and shares the pending
request with active observers. A newer save takes precedence. Only a confirmed
empty credential for a known cloud model offers setup in place of a new start.
The stop action and progress for existing sessions remain available.
Desktop update checks are frontend/Tauri-owned rather than Python-backend
work. Installed builds check the configured Tauri updater endpoint in the
background after startup and then about once per week, cache the result in
local storage, and suppress update prompts while recording or transcription is
active. Users can install, defer for a day, skip the current version, or open
release notes from Settings. The Windows tray runs its own explicit check and
one-click installation through the configured Tauri plugin. Its progress and
retry state survive dismissal of the panel and closure of the main WebView.
The WebView fallback also offers installation directly.
Both tray surfaces show the installed version, link to Meetings and display the
registered shortcuts, including the effective Windows fallback. A selection
in an already mounted Settings page uses the same section navigation as the
sidebar and saves the focused field before changing sections.
WebViews use the updater guest API for checks only. The shell owns the signed
download and installation for all three entry points under one tray-state
admission. Each WebView confirms its own uninterrupted idle activity feed
before the download and again after the final backend read. Reloading or
closing that document cancels the pending transfer.
An authenticated read of `/api/runtime/update-readiness` before and after the
verified transfer binds the handoff to an idle controller and audio generation.
Re-reading the same URL and session token leaves the activity socket open.
The shell also checks the File import generation and reserves it only for
launch. Any import during the download invalidates the package. After joining
standby, Rust excludes pending shortcut dispatches and blocks new presses.
Push-to-talk releases still reach the owner of the previous gesture.
Rust requests a conditional shutdown on the verified managed
connection at `POST /api/runtime/update-reservation`. The backend counts
mutations from before request body reads through cleanup, including uploads
that outlive their WebView. An unresolved queue commit also prevents
shutdown. Direct microphone starts, recovery scans and
podcast workers share the same gate. Work overlapping the final storage
read wins. Otherwise the server closes admission and signals shutdown in
one event-loop turn. Rust requires the matching acknowledgement, seals the
same managed generation and waits for exit before installer verification,
extraction or launch. The tray and windows stay available. Failure or a
lost acknowledgement leaves the supervisor able to recover unless an
explicit exit has taken over.
A successful installation holds the gate through restart. Both checked-in
and generated updater configurations select quiet NSIS installation.
Unsigned/dev builds keep the updater plugin wired but are expected to report
that release updater configuration is missing.

Interface locale is independent from transcription and output-language
settings. `LocaleProvider` resolves `scriber-ui-locale` first, then the browser
language, persists explicit `de`/`en` choices, updates the document language,
and provides locale-aware date/number formatting. Main, tray-panel, and native
overlay WebViews each mount the provider and synchronize through the shared
WebView storage origin. The provider also sends the bounded `set_ui_locale`
command to Tauri so native recording/update tray tooltips switch immediately;
the command accepts only `de` or `en` and never changes backend language or STT
configuration.

## Tauri Shell

`Frontend/src-tauri/src/lib.rs` owns desktop shell duties:

- Start or attach to a backend after validating `/api/health`. Attaching to an
  already-listening process additionally requires a successful token-protected
  `/api/runtime` identity probe, so a stale Scriber worker with a different
  shell session token cannot be mistaken for the current backend.
- Choose a free loopback port when the default is occupied.
- Pass `SCRIBER_SESSION_TOKEN` and `SCRIBER_DATA_DIR` to managed workers.
- Enforce a Windows single-instance mutex plus an auto-reset restore event. A
  second launch performs no backend/audio initialization, signals the primary
  process, and exits; the primary then shows, unminimizes, and focuses its main
  window through the same tray-safe path.
- Closing the main window destroys its WebView while the shell and backend keep
  running. A tray action or second-instance signal recreates the window;
  explicit Quit still drains backend/audio work before process exit.
- Register the three global shortcuts through Tauri after authenticated backend
  readiness. Fresh defaults are `Ctrl+Shift+D` (Live Mic), `Ctrl+Shift+F`
  (post-processing), and `Ctrl+Shift+M` (Meetings); existing `.env` and saved
  Settings values win. Startup/authentication/primary registration failures
  stay pending and retry. Optional conflicts keep successful shortcuts alive as
  a stable degraded state until the next explicit refresh; all registration and
  shortcut-capture mutations share one serialized lane.
- Dispatch the optional live post-processing shortcut to
  `/api/live-mic/toggle-post-processing`. The Meeting shortcut first reveals,
  unminimizes, focuses, and navigates the main WebView to `/meetings`, then
  dispatches the Meeting detection endpoint. A monotonic pending-navigation
  handshake preserves route requests fired before the WebView listener exists.
- Own Windows autostart through
  `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. The app-data preference
  marker remains authoritative across reinstalls: startup reconciles an
  `enabled` marker to the current executable path and removes a stale entry for
  a `disabled` marker. A missing marker alone receives the first-run default.
- Keep manual NSIS version upgrades on the same non-destructive overlay path as
  the in-app updater. The reviewed custom installer template skips Tauri's
  upgrade maintenance prompt because its first choice runs the old uninstaller,
  intentionally unpins Start-menu/taskbar shortcuts, and removes the autostart
  registry value. Same-version maintenance, downgrades, required WiX migration,
  and explicit standalone uninstall retain their upstream behavior.
- Own tray/menu shell actions: open/focus, restart backend, quit, and tray
  status/icon updates for recording and available desktop updates.
- Keep the Windows PE/taskbar identity and every tray state on the same
  contrast-safe white-disc feather. The source remains the canonical vector
  feather in `Frontend/client/public/favicon.svg`; the Windows generator wraps
  it in the disc and renders each ICO frame natively rather than enlarging the
  32 px tray bitmap. Tauri reapplies the dedicated 256 px runtime window image
  before the main window is revealed or restored. Because the current Tauri/Tao
  `set_icon` path sets only the small per-window icon, Rust additionally sends
  `WM_SETICON` for both `ICON_BIG` and `ICON_SMALL` using HICONs created from
  the native 256 px and 32 px ICO frames and retained for the process lifetime.
  This keeps the live taskbar HWND authoritative instead of falling back to a
  stale PE/class icon. Update and recording states
  add only a bounded blue or red lower-right badge, generated together with
  their raw RGBA runtime pairs by `scripts/generate_tray_state_icons.py`. The
  WebView brand mark remains theme-aware and unboxed on light surfaces.
- Keep the recording overlay off the taskbar and leave the foreground
  application focused. Windows owns a native layered window on a dedicated
  message thread. Show it without activation, acknowledge physical visibility
  through `IsWindowVisible` and keep level updates off the blocking path.
  Hovering the capsule reveals Stop. The press must begin and end inside
  the round Stop button. An explicit retry uses the entire labeled capsule.
  Hide and mode changes invalidate pending presses.
- On WebView platforms the shell dispatches prepare, show and hide through
  Tauri's window API and checks the physical state before publishing the
  renderer event. Both paths expose requested and native visibility through
  `overlayStatus`. Terminal WebSocket messages cannot confirm a native hide.
  Private shell IPC acknowledges every complete response before pipe
  reclamation, contains worker panics, and retains rollback semantics only for
  successful audio lifecycle starts.
- Initialize the Tauri updater plugin. Release builds provide updater endpoint,
  public key, and signed artifacts through build-time configuration; Windows
  updater installation runs in Tauri's quiet mode from both tray and main window.
- Run worker crash recovery and write crash metadata. A managed worker that
  remains alive but fails `/api/health` is given a bounded 30-second recovery
  window, then is gracefully stopped (hard-killed only as fallback) and
  restarted; `SCRIBER_BACKEND_UNHEALTHY_TIMEOUT_MS` can tune that window.
- Request authenticated graceful worker shutdown before restart or shell exit,
  wait through the backend's bounded persistence/cleanup window, and use hard
  process termination only as fallback.
- Avoid visible console windows for the Python child on Windows.
- Own the installed frontend asset bundle through Tauri `frontendDist`; the
  backend sidecar remains API-only unless a developer explicitly points
  `SCRIBER_FRONTEND_DIST_DIR` at a frontend build.

Tauri must not become the owner of recording state. Route recording commands
through backend endpoints.

Local `npm run tauri:dev` uses `beforeDevCommand = npm run dev:tauri`, which
builds the current `scriber-audio-sidecar` before starting Vite. Cargo keeps
`default-run = "scriber-desktop"` because the package contains both desktop and
audio-sidecar binaries. These development contracts prevent stale capture code
and multiple-binary ambiguity from producing misleading Meeting device-test
results.

Rust audio:

- `Frontend/src-tauri/src/audio_sidecar.rs` is a separate Cargo binary reserved
  for crash-isolated audio capture work.
- The sidecar currently exposes `--self-test` and `--stdio` JSON-lines commands
  for `ping`, `capabilities`, `captureStart`, `captureStop`, `prewarmStart`,
  `prewarmStop`, and `shutdown`.
- With explicit `SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE=1`, the sidecar can create
  a private Windows named pipe and write synthetic `pcm_i16_le` frames using the
  shared `SAF1` frame protocol. This is a transport/lifecycle harness, not a
  microphone engine.
- With the same explicit synthetic flag, the sidecar can also start a synthetic
  idle prewarm session. It keeps a long-lived sidecar process, tracks observed
  and buffered frame counts, and returns stop-health data through
  `prewarmStop`. This validates prewarm lifecycle plumbing only; it does not
  yet adopt a WASAPI idle stream into active capture.
- By default, the sidecar opens a Windows capture endpoint through WASAPI shared
  mode, converts supported float/PCM mix formats to requested `pcm_i16_le`
  blocks, and writes those blocks to the same `SAF1` frame pipe. Python may pass
  a redacted native endpoint hash for selected-device capture; if a non-default
  request has no native hash, capture fails before first frame. There is no
  Python `sounddevice` capture fallback.
- Private shell IPC exposes `audioEndpointInventory` for Rust/WASAPI capture
  endpoint diagnostics. It returns friendly names, redacted endpoint hashes,
  active state, and default roles without raw IMMDevice IDs. Backend audio
  diagnostics include this as `microphone.rustNativeEndpointInventory`, and the
  private PortAudio-to-native mapping prefers that Rust inventory before
  falling back to PyCAW or PortAudio-only mapping.
- `Frontend/src-tauri/src/audio_sidecar_client.rs` is the Tauri-side client for
  sidecar handshakes. It discovers only allowlisted sidecar executable names,
  supports `SCRIBER_AUDIO_SIDECAR_EXE` for local prototype runs, starts sidecar
  children hidden on Windows, validates protocol/request IDs, keeps successful
  capture sidecars keyed by `streamId`, and reports only redacted path hashes.
- Private shell IPC routes `audioCaptureStart`, `audioCaptureStop`,
  `audioPrewarmStart`, and `audioPrewarmStop` through the sidecar client when
  an executable is available. `SCRIBER_RUST_AUDIO_DISABLE_WASAPI_CAPTURE=1`
  exists only for tests that need the explicit unavailable path.
- `audioCaptureStop` preserves sidecar health fields, including stop reason,
  writer connection state, total/prebuffer/live frames written, bytes written,
  writer error, uptime, PID, and exit status. Python stores these in nested
  active-capture diagnostics for support bundles and long-run smokes.
- A successful capture writes one zero-payload `SAF1` end-of-stream control
  frame after its final PCM block. The Rust/Python protocol accepts this as the
  only zero-frame record; Python validates its sequence and waits for it after
  an acknowledged sidecar stop. Missing EOS is retained as a mid-session
  failure instead of treating pipe closure as successful delivery. Python keeps
  accepting tail audio until that marker and drains its downstream audio queue
  before final provider shutdown. Rust finalizes optional preparation only
  after EOS and reports QPC markers for last audio, capture stop, and
  encoder-tail start/completion.
- `audioCaptureStart` may carry a strict `audioPreparation` plan. The current
  capture-lab implementation is `wav_pcm16_virtual`: a bounded worker
  retains shared PCM segments and creates a virtual RIFF header without
  reassembling a second whole PCM buffer. It advertises
  `productionReady=false` and `artifactExposed=false`.
  `wav_pcm16_file_v1` is the production artifact path for the exact
  Speechmatics batch/WAV route. Tauri creates an unguessable bounded lease path;
  the sidecar reserves the 44-byte header, streams PCM after each successful
  frame-pipe write, and patches the RIFF/data sizes only after capture/EOS.
  Tauri validates the returned lease/path, file length, and WAV sizes before
  handing ownership to Python. The provider opens that file directly and calls
  `audioCaptureArtifactRelease` after upload; shell shutdown removes any lease
  left behind by backend failure or restart. Activation enables this plan
  only when its frozen route contains the exact `speechmatics_async` /
  `batch_v2` / `enhanced` capability ID and current revision, verified
  `wav_pcm16`, generated preparation marker, and default endpoint fingerprint.
  Missing/stale metadata and custom endpoints fail closed to the Python PCM
  spool without starting the Rust candidate.
  Frame-pipe delivery remains authoritative and queue pressure, size overflow,
  or worker/capture failure invalidates only the derived file so the existing
  Python PCM spool can finish safely. The installed 2026-07-21 no-regression
  matrix did not promote this path, so
  `SCRIBER_SPEECHMATICS_CAPTURE_TIME_WAV` remains default-off.
- Python Rust-frame diagnostics also record frame-pipe frames/audio frames read,
  bytes read, sequence/protocol error counts, first-frame read timing, reader
  end reason, and last frame metadata without exposing raw pipe paths.
- `MicrophoneInput.ensure_stream_health()` can restart source-owned frame
  sources when the reader/stream becomes inactive during active recording. For
  Rust WASAPI capture it first performs `stop(close=false)` so stale
  `streamId` and frame-pipe state are released, then starts a fresh sidecar
  source. Active-capture diagnostics expose health restart count, latest health
  check reason, latest restart reason, and restart error.
- The Rust frame reader distinguishes `SAF1` prebuffer frames from live frames
  and rejects prebuffer frames that arrive after live frames.
- Synthetic and WASAPI sidecar capture can mark the requested leading frames as
  `SAF1` prebuffer frames and return writer-side prebuffer/live counts on stop.
- The sidecar client keeps successful capture processes keyed by `streamId` and
  successful synthetic prewarm processes keyed by `prewarmId`. Backend restart
  and shell exit drain both registries.
- `src/microphone.py` always uses the Rust frame-pipe source for live
  microphone capture. `SCRIBER_AUDIO_ENGINE` is accepted only for backwards
  diagnostic compatibility and no longer selects Python capture.
  Readiness requires a successfully delivered live frame, not PREBUFFER alone.
  The default first-live failure deadline is three seconds and returns immediately
  on readiness; it adds no fixed delay to a warm start. Failures retain the measured
  wait before native stop so delayed devices and empty/broken pipes are distinguishable.
- `src/mic_prewarm.py` uses the Rust prewarm manager as the only app-level
  idle-prewarm implementation. It keeps `audioPrewarmStart` alive during idle,
  hands the `prewarmId` plus its immutable resolved route to the next Rust
  capture, and records redacted adoption diagnostics. A valid route lease skips
  a second PortAudio/native inventory pass at hotkey time; native endpoint events
  and Settings route changes invalidate the cache and rebuild idle prewarm.
  Favorite restoration also invalidates an unpublished start already in flight.
  Route reconciliation waits outside the manager lock for the old generation's
  cleanup before starting the current route. An unconfirmed stop retains native
  ownership and prevents replacement until reconciliation succeeds; a concurrent
  Stop or capture transition supersedes the restart. Adoption keeps its strict
  route/configuration comparison.
- A compatible leased WASAPI session is promoted without stopping or opening a
  second `IAudioClient`. The running prewarm worker atomically redirects new
  blocks into a bounded handoff tail while the capture pipe connects, writes the
  snapshot and tail exactly once as PREBUFFER, and then writes live frames. Rust
  re-resolves and compares the actual endpoint before exposing any buffered
  audio. The promoted capture owns the worker through response acknowledgement,
  capture stop, and cleanup.
- On process startup, persisted Always-on prewarm waits for DeviceMonitor's
  forced initial PortAudio refresh callback, including favorite-device
  resolution, and then starts against the final device inventory. A
  three-second bounded fallback starts prewarm even if initial device discovery
  cannot report completion. Normal hotplug callback ordering remains unchanged.
- The passive Rust WASAPI probe and active Rust capture path share the same
  redacted SHA-256/16-hex native endpoint hash contract, so selected-device
  probe evidence is comparable with selected-device capture evidence.
- The standard installer bundles the sidecar under `audio-sidecar/`; this is
  the default live microphone engine.

## Contracts

REST:

- `/api/health` is public and used for readiness.
- `/api/runtime` is token-protected when `SCRIBER_SESSION_TOKEN` is configured.
- `/api/runtime/frontend-ready` records non-secret proof that the WebView reached
  the backend.
- `/api/runtime/logs`, `/api/runtime/post-processing-diagnostics`, and
  `/api/runtime/support-bundle` are token-protected.
- `/api/metrics/hot-path` includes a bounded `postProcessing` snapshot so live
  dictation failures can be correlated with timing data without storing
  transcript text.
- The hot-path tracer has one canonical marker vocabulary spanning activation,
  visible recording state, microphone/audio readiness, stop/finalization,
  provider request/response, parsing/post-processing, injection, and external
  text observation. It preserves legacy all-pairs segments, while canonical KPI
  helpers expose activation-to-observed-text and stop-to-observed-text without
  fabricating absent or reversed measurements.
- Installed provider replay binds each marker and the target observer to exact
  run, sample, session, process generation, target generation, and Windows QPC
  identity. `final_text_observed` comes from the separate target-window observer
  after exact fixture hash/length validation; backend injection completion is
  only an earlier marker. The replay arm route stops at `activation_armed` and
  stores the target guard; it does not construct a provider pipeline. An exact
  one-shot native hotkey callback or primary-button command must claim the same
  run/sample/lane before the controller can start. Lane mismatch, missing QPC,
  duplicate activation, or an unarmed marker fails closed and remains unknown.
- The controlled matrix runs Microsoft, Soniox, and Speechmatics with 5-, 15-,
  30-, and 60-second fixtures. Speechmatics keeps the real capture, Batch-v2
  adapter, JSON-v2 parser, injection, and external observer chain, while a
  one-shot local raw transport reads and validates the complete WAV without a
  credential, network call, or billable request. Microsoft's local transport
  enforces the frozen Azure URL/API/model/locale/definition and credential
  sentinel, then independently decodes the bounded upload MP3 with bundled
  ffmpeg. Its decode must equal a pre-activation reference derived from the
  hash-verified PCM fixture, with only the bounded all-zero capture tail allowed.
  Microsoft and Speechmatics transports additionally bind the actual preparation
  implementation to the frozen expected implementation; a production fallback
  is allowed but makes the benchmark sample ineligible. Each provider-duration series retains separate
  distributions for activation-to-observed-text and stop-to-observed-text.
  Promotion requires every series to be valid and no slower than the matching
  baseline; legacy provider-final tails remain diagnostic and are neither
  pooled nor scored. Non-speech overhead is emitted only for a byte-, format-,
  duration-, and phase-attested fixture. The final matched matrix passed every
  correctness/cleanup gate but found canonical regressions for both candidate
  paths. `SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3` and
  `SCRIBER_SPEECHMATICS_CAPTURE_TIME_WAV` therefore remain explicit opt-ins;
  their default/control preparation implementations are
  `post_stop_ffmpeg_mp3_v1` and
  `python_reserved_wav_header_v1`, respectively.

WebSocket:

- Events include `apiVersion`.
- Known events include `state`, `status`, `transcript`, `audio_level`,
  `input_warning`, `transcribing`, `session_started`, `session_finished`,
  `history_updated`, and `error`.
- Contract builders and validators live in `src/core/ws_contracts.py`.

Tests:

- REST contract tests live under `tests/contract/` and `tests/test_web_api_security.py`.
- WebSocket contract tests live in `tests/contract/test_ws_events.py`.

## Data and Persistence

Runtime data resolves through `src/runtime/paths.py`.

Desktop runtime stores writable data under `SCRIBER_DATA_DIR`:

- `.env`
- `settings.json`
- `transcripts.db` plus WAL/SHM
- `downloads\`
- `models\`
- `logs\`
- `support-bundles\`

The installed app must not rely on writing to the install directory.

Local transcript polishing has two intentionally separate artifact boundaries:

- The installer contains one checksum-locked llama.cpp b10158 Windows runtime
  under `backend\tools\local-polishing`. Its Vulkan backend is preferred and
  the same distribution contains CPU fallback libraries. No inference
  executable is accepted from Hugging Face.
- The sole model identity is `qad_q4_0`, for the LFM2.5 350M Production
  QAD-Q4_0 GGUF. Public immutable commit
  `d64f8a14a09b2916000d969edd18bc411745e53a` in
  `Buttermilk03/scriber-lfm2.5-350m-polishing-de-qad-v1` carries the exact
  PRAXIST attribution, model, schema-2 LFM safety policy, manifest, and license
  files. Installation downloads anonymously into
  `SCRIBER_DATA_DIR\models` and verifies the catalog-bound size and SHA-256 of
  every artifact before activation. Retired Gemma Q8_0/BF16 revisions remain
  legacy-removal and rollback identities only. The feature uses GGUF rather
  than ONNX, and no alternative quantization or comparison path is authorized.

The separate training boundary uses only `ml/scriber_polishing_v2` and the
fresh, bound 2,000-pair German Word corpus. The 1,600/200/200 split was
deterministically shuffled before training, and Production reconstructed all
2,000 parents plus one Identity and one Noisy child per parent. Earlier
Soniox/Azure/Cerebras attempts, Scriber transcript databases, legacy polishing
corpora, SAPI/Qwen audio, and historical technical PRAXIST smoke artifacts are
explicitly excluded from the winner's quality inputs. The resulting weights
are Generated Output from
`Praxist by Sapient Intelligence`. The owner explicitly confirmed aggregate
annual revenue of USD 0 including affiliates on 2026-09-01; the public package
retains the required attribution.

Vulkan startup is device-explicit rather than host-order-dependent. The exact
manifest-verified b10158 executable is first run with `--list-devices` in a
bounded child process. Only one unambiguous `NVIDIA ` row is eligible, and a
second probe with the self-generated physical index in the child-only
`GGML_VK_VISIBLE_DEVICES` environment must expose that same device alone as
logical `Vulkan0`. Malformed output, non-empty probe stderr, multiple NVIDIA
devices, or a remap mismatch skips Vulkan and preserves the CPU fallback; no
process-wide environment is changed. If that isolated server then exits with
b10158's exact `vk::PhysicalDevice::createDevice: ErrorExtensionNotPresent`
failure, one newly constructed server may retry with child-only
`GGML_VK_DISABLE_BFLOAT16=1`. The packaged Production QAD factory already sets
that compatibility flag on its first Vulkan launch: a physical adapter exposed
as `Vulkan1` is isolated with `GGML_VK_VISIBLE_DEVICES=1` and appears to the
child as logical `Vulkan0`. Any failure of that compatibility process proceeds
to CPU. A crashed process is closed and never reused.

The public QAD catalog also owns a versioned inference contract.
Schema v1 is retained only for the exact retired Gemma installation/rollback
identities. The candidate schema v3 binds one exact UTF-8 LFM prompt template
and SHA-256 as
`plain_completion_v1`, fixes `generation_max_new_tokens=384`, requires
`plain_text_v1`, and sends the raw transcript directly to `/completion` without
applying a chat template or inserting KEEP markers. Runtime output is still
checked for critical values, content loss/addition, control markup, repetition,
and unsafe structure. Both paths use llama.cpp b10158's exact non-OAI
termination evidence: `stop` must
be true, `stop_type` must be `eos` or `word`, `truncated` must be false, and the
reported `tokens_predicted` must remain below the requested budget. `limit`,
`none`, truncation, budget exhaustion, malformed evidence, or output-safety
rejection returns the unchanged input transcript.

The original QAD candidate failed its first real Windows product-manager E2E
and was not shipped. The later selected artifact reproduced 600/600 frozen
runtime-regression cases exactly with zero protected mutations and zero safety
rejections. Its public commit and all downloaded files are immutable and
byte-verified; the same fail-closed safety path still returns the original text
for any unsafe unfamiliar output.

Post-processing diagnostics are intentionally metadata-only. The backend records
bounded recent attempts with status, configured model, prompt/output character
counts, duration, fallback state, and sanitized error summaries. These entries
are visible in the Debug Console, included in hot-path metrics, and written to
support bundles as `post-processing-diagnostics.redacted.json`; neither raw
transcript text nor processed output belongs in any of those surfaces.

## Provider Boundary

`src/core/provider_audio_formats.py` is the single capability registry for
provider audio acceptance. Entries are exact provider/route/model-family keys
with separate batch and realtime sets, evidence metadata, a verification date,
capability revision, upload bound, preferred generated formats, and a narrower
direct-pass-through allowlist. Container and codec are distinct: OGG/Vorbis,
OGG/Opus, WebM/Vorbis, and WebM/Opus are different values, and generic OGG or
WebM documentation is never promoted into an exact codec claim. Exact lookup
rejects unknown/custom routes and inactive entries. The active `openrouter_stt`
route selects the exact `microsoft/mai-transcribe-2.5` model for new work and accepts
WAV/PCM16, MP3, or FLAC as inputs. Its adapter posts base64-encoded MP3 in the
JSON `input_audio` field to OpenRouter's `/api/v1/audio/transcriptions` endpoint and reuses
the same `OPENROUTER_API_KEY` as existing OpenRouter summarization and
post-processing. New MAI-Transcribe-2.5 requests enable Azure enhanced mode
and select the clean transcription style through OpenRouter's provider options.
Eligible File and YouTube routes request `verbose_json` with
`timestamp_granularities[]=word` and preserve returned word timestamps. Native
speaker evidence is accepted only when the response actually contains it;
custom vocabulary is not enabled on this route. Frozen text-only routes and
MAI-Transcribe-1.5 retain their separate request contract. Direct
`azure_mai` remains a separate Azure credential, endpoint, audio-preparation,
and capability path. The OpenRouter route is not marked five-hour-capable
without exact long-input evidence.
New OpenRouter file/YouTube and buffered live requests always upload MP3:
in-budget MP3 originals pass through, while other inputs use mono 64-kbit/s
MP3 at every duration. The logical source limit is 2 GiB. New 2.5 requests
budget 18,746,928 MP3 bytes per part, reserving 4,096 bytes of the 25,000,000-byte
JSON body for fields in addition to the base64 data. `openrouter_audio` preserves
in-limit MP3 originals. Necessary parts have a versioned manifest containing
original-time upload and ownership intervals. Adjacent uploads share a short
context zone, normally eight seconds; a bounded local PCM scan prefers quiet
boundaries without requiring additional FFmpeg filters. Every derivative is
probed and checked against the actual request limit before HTTP, including VBR
inputs. Temporary derivatives are released by their owning context.
MP3 packet-copy boundaries are frame-aligned rather than sample-exact. The
manifest records a conservative 250-ms source-clock tolerance for derivatives
(zero for unchanged originals); provider word timing remains distinct from
this source-clock precision. Stage evidence retains `audioBoundaryToleranceMs`.
The file adapter sends parts sequentially under one deadline and publishes a
complete transcript only after every part succeeds. `transcription_merge`
rebases word times, uses monotone text-and-time alignment within the overlap,
and preserves genuine repetitions. Conflicting words or missing word timing
retain the recognized text and produce structured boundary warnings for the
transcript detail view. A warning never becomes a spoken transcript segment.
There is no global LLM rewrite or automatic paid boundary repair. Speaker IDs
remain part-scoped unless matching overlap evidence supports a mapping.
File ingest bypasses generic WebM recompression for OpenRouter MP3s. Frozen
MAI 2 and 1.5 multipart jobs still send the original MP3 bytes.
WAV/FLAC acceptance and base64 JSON transport are retained for frozen legacy
jobs, with the conservative 25,000,000-byte serialized JSON budget. Audio limits
remain enforced after preparation and again before HTTP; request spools are
bounded and cleaned on success, rejection, and cancellation. Only confirmed
429 rejection may replay the retained source within the existing retry budget.
Exact MAI 2 and 1.5 capabilities remain available for frozen Azure/OpenRouter
jobs and explicit Azure overrides. Recovery preserves their original capability
identity and request model, including locally durable provider results.

Provider limits were checked against official documentation on **2026-10-02**,
with the MAI 2.5 limits checked on **2026-12-04**:

| Route | Per-request provider boundary | Implementation distinction |
| --- | --- | --- |
| Microsoft Speech REST `2025-10-15`, MAI | Less than 250 MB and less than two hours; WAV, MP3, FLAC | Conservative decimal conversion: 249,999,999 bytes and 7,199,999 ms. The logical local source limit is separate. |
| OpenRouter JSON, MAI-Transcribe-2.5 | 25 MB JSON body and at most two hours per request | Scriber budgets 18,746,928 MP3 bytes for base64 encoding and provider options. The duration comes from the Microsoft model card. |
| OpenRouter multipart, frozen MAI-Transcribe-2 | 25 MB raw MP3 and at most two hours per request | Scriber retains the multipart upload and duration bound of the frozen request. |
| Soniox async | At most 300 minutes | No public numerical per-file byte limit was found. The documented 10 GB is total stored-file capacity; Scriber's local 2 GiB admission bound is not a Soniox limit. |

Soniox uploads remain whole-file requests up to that duration. Inputs beyond
300 minutes are rejected before transcription; this change does not introduce
multi-job Soniox segmentation. No OpenRouter byte policy is applied to Soniox.

Sources: [Microsoft REST](https://learn.microsoft.com/en-us/rest/api/speechtotext/transcriptions/transcribe?view=rest-speechtotext-2025-10-15),
[MAI integration](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-transcribe),
[OpenRouter STT](https://openrouter.ai/docs/guides/overview/multimodal/stt),
[Soniox limits](https://soniox.com/docs/stt/async/limits-and-quotas), and
[Soniox upload API](https://soniox.com/docs/api-reference/stt/files/upload_file).
Microsoft's model cards list 300 MB and two hours. Scriber follows the
narrower upload limit for the actual endpoint. Microsoft also describes
diarization as supporting shorter recordings, without publishing a separate
numeric duration in its MAI REST guide.
[MAI 2.5 model card](https://microsoft.ai/pdf/MAI-Transcribe-2.5-Model-Card-Memo.pdf)
and [MAI 2 model card](https://microsoft.ai/pdf/MAI-Transcribe-2-Model-Card.pdf).

Durable File checkpoints are job-owned, source-hash and frozen-route bound.
The manifest and each successful provider result are committed before advancing
to another paid part. Explicit resume reuses completed parts and requests only
work known not to have succeeded. In-flight requests without a durable response
remain ambiguous and are never silently repeated. Source files required for
resume remain owned by the job; deleting the transcript also removes its
checkpoints. Soniox remote IDs allow polling and fetching an existing job;
`client_reference_id` is not treated as an idempotency guarantee. A synchronous
Microsoft/OpenRouter result lost before local persistence cannot be recovered
without a potentially chargeable new request. Automated fixtures validate these
local contracts, not provider recognition quality or billing.

Azure also preserves an already frozen, verified WAV/FLAC representation when
it fits both request limits. Prepared audio carries the duration measured by
its output probe, bound to the verified file size and modification time. A
changed file fails before HTTP; older objects without that evidence require a
local exact-format probe. Oversized frozen WAV/FLAC requests fail before HTTP
rather than silently changing their recorded format. Automatic overlapping
segmentation currently operates on the normal prepared MP3 path.

Deleting a checkpointed Soniox transcript first moves known remote resource IDs
and their frozen region into a credential-free cleanup outbox. Local deletion
does not wait for the network. Bounded background and startup attempts delete
the remote transcription before its file and acknowledge only confirmed
deletion (including an already-absent resource); failures remain durable for
later cleanup. An upload whose response was lost before its remote ID was
recorded cannot be identified by this local outbox.

File-backed direct transcription probes the real stream with ffprobe before
selection. An allowed lossy original below the effective upload bound is
borrowed unchanged, preserving compact MP3/Opus/AAC without another lossy encode.
New batch encodes prefer mono 64-kbit/s MP3 where the exact route accepts it;
lossless originals also use this preparation. Meta Voice remains WAV-only.
Otherwise preparation creates one implemented WAV PCM16, MP3, FLAC, OGG/Opus, or
WebM/Opus derivative through the resolved ffmpeg tool, validates its nonzero
size and limit, supplies an exact content type, and deletes it when the async
preparation scope ends. The pipeline revalidates frozen capability id/revision,
route, exact format, file existence, and byte length before opening the provider
session.

Production controller-created pipelines share one `ProviderHttpTransport` on
the backend event loop. Its bounded aiohttp connector retains DNS and TCP/TLS
state across sequential direct requests, uses Happy Eyeballs, has no cookie jar
or periodic warm traffic, and is closed during backend shutdown. Per-request
views attach canonical request/chunk markers. Retained diagnostics include only
opaque flow ids, bounded provider labels, hashed origins, DNS/connection reuse
state, bounded counts, and durations. They exclude URLs, paths, queries,
headers, bodies, filenames, and transcript text. If an exception occurs after
`request_started`, File/YouTube retry handling converts it to an unknown remote
acceptance outcome and suppresses automatic replay. The same no-replay rule
applies when the provider has returned a result but its first durable
provider-stage write cannot be confirmed. Recovery may continue without a
second cloud request only from a validated durable StageResult.

Provider selection is owned by backend configuration and persisted settings.
Soniox is the default STT family: realtime live transcription uses
`stt-rt-v6`, while Soniox Async file and YouTube transcription defaults to
`stt-async-v6`. `SCRIBER_SONIOX_RT_MODEL` and
`SCRIBER_SONIOX_ASYNC_MODEL` remain escape hatches for provider compatibility,
but older Soniox realtime and async models are not release defaults.
`SCRIBER_SONIOX_REGION` defaults to `us` and is the single data-residency route
for all Soniox transports. `eu` selects `api.eu.soniox.com` for REST upload,
polling, transcript retrieval, and cleanup, plus `stt-rt.eu.soniox.com` for
Pipecat live STT and both Meeting preview streams. The region is validated at
the Settings boundary and frozen when a processor or stream is created; Scriber
does not fall back across regions. Soniox regional access remains project/key
specific, so the API-key dialog directs users to request organization access,
create an EU project, and use that project's key.
On live Soniox Realtime stop, Scriber sends Soniox's documented empty
end-of-audio WebSocket frame, waits briefly for either a provider receive-task
finish or a final transcript frame, then shuts the local pipeline down. Once a
final transcript frame has arrived, Scriber must not wait on a reconnecting
Soniox receive task; `SCRIBER_SONIOX_RT_STOP_FINAL_TIMEOUT_SECONDS` exists only
as a bounded troubleshooting override for unusually slow finalization.

Modulate.AI is exposed as `modulate` for multilingual streaming and
`modulate_async` for multilingual batch. The streaming adapter sends 16-kHz
mono `s16le`, explicitly disables partial results, speaker diarization, emotion,
accent, deepfake, and PII/PHI signals, and forwards only text from provider-final
messages. The API requires the credential in the WebSocket query string, so the
complete connection URL is never logged and provider errors pass through a
credential/query redactor. The batch adapter explicitly disables the same
optional outputs and reduces the response to top-level final text plus bounded
duration before it can enter Scriber state; Modulate's unavoidable utterance
array is discarded at that boundary. The current direct batch route enforces
the documented 100-MB upload limit and advertises neither native diarization nor
provider timestamps. Meeting finalization first creates a task-owned 64-kbit/s
WebM/Opus derivative and caps this route at three hours, keeping normal
multi-hour recordings below that file boundary without claiming five-hour
support.

Azure MAI-Transcribe-2.5 and 2 request native diarization with top-level
`diarization.enabled=true` and `enhancedMode.modelOptions.timestamps="word"`
for File, YouTube, Podcasts, and Meeting finalization. Direct Azure requests
on these models, including Live Mic, enable enhanced mode and default to `modelOptions.transcribeStyle="clean"`;
Live Mic omits diarization. Native phrase speaker IDs and complete word timing
are preserved. Incomplete word lists retain their complete provider phrase.
The local fallback splits phrase-only text across local turns with explicitly
estimated alignment, rather than assigning a recording-wide phrase to one voice.
The request contract follows the [Microsoft MAI documentation](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-transcribe),
verified 2026-12-04. Legacy MAI-1.5 explicit verbatim callers keep their contract.

Azure MAI 2.5 and 2 MP3 inputs carrying ID3 metadata use a frozen `audio_only_remux` preparation:
ffmpeg copies the first audio stream without metadata or cover images, preserving
the original file and avoiding lossy recompression. This repairs the reproduced
Azure `invalid_audio` rejection of podcast #145 before the first provider request.
Received HTTP errors remain bounded provider errors instead of being hidden by
the unknown-outcome message. Only the explicit Azure HTTP 503
`diarization_unavailable` rejection permits one additional file request on MAI 2.5 or 2:
the adapter reopens the same audio and requests clean text without diarization.
Generic service errors, HTTP 408, and transport ambiguity never trigger it.
The durable job fence remains active, including after a failed recovery request.
Successful text-only recovery is persisted in stage evidence and shown in
Transcript/Meeting detail; local speaker assignment is skipped for that result.
Failed podcast transcripts expose their exact current episode link
through the Podcast API, so File history and transcript detail can use the same
explicit queue operation as the Podcast page. A retry allocates a new transcript
identity and reuses retained audio; it never overwrites the old failed attempt.

Speaker diarization is a batch-transcription feature, not a live dictation
feature. File and YouTube jobs enable provider diarization where the current
backend adapter has both a supported provider request flag and a stable
speaker-output path. This covers Soniox async/direct, Mistral async/direct,
Smallest AI async/direct, AssemblyAI async/direct, Gladia pre-recorded
file/YouTube transcription, Deepgram async/direct, OpenAI async/direct, and
Speechmatics async/direct when those providers are used for batch jobs. These paths produce
anonymous `[Speaker n]` labels. Live microphone transcription explicitly
disables speaker diarization and ignores provider speaker metadata at the
callback boundary so single-speaker dictation is inserted as plain text. True
known-speaker name identification is not enabled unless Scriber gains a
UI/config source for provider-specific known speaker names or enrollment
identifiers. OpenAI live dictation uses Pipecat's OpenAI Realtime STT service
with `gpt-live-transcribe`; full recording/file OpenAI transcription is
exposed through the dedicated `openai_async` direct adapter (`gpt-transcribe`).

Live Mic treats interim text as replaceable display-only state. Pipecat
`InterimTranscriptionFrame` values may be broadcast to the active WebView, but
the controller and text injector append only final `TranscriptionFrame` values.
Consequently ElevenLabs manual-commit previews are neither persisted nor
inserted; only the committed transcript is durable output.

Streaming File/YouTube transcription commits the final audio before sending
`EndFrame` and requires an answer for every committed segment. A missing tail
fence or timed-out provider answer fails the job instead of publishing partial
text as complete; an answered empty transcript remains valid for silence.
Short, nonempty tails are padded with at most 250 ms of silence to satisfy the
provider's minimum commit size without discarding the last part of a word.
Empty input never creates a padding-only commit.

Pipecat/Silero VAD is opt-in through `SCRIBER_SEGMENT_SPEECH_WITH_VAD` and the
Settings toggle for segmented and async Live Mic routes. Native provider
realtime streams never load, attach, or replenish Silero, regardless of the
persisted preference; Settings shows the effective switch as off and disabled
for those selections and discards any unused analyzer warmed for the previous
provider. When disabled on an eligible route, HTTP-style providers
receive one synthetic recording-wide turn that closes on stop. The Settings
write does not import the pipeline merely to clear a warm analyzer: a loaded cache is
discarded immediately, while a cold or concurrently importing runtime records
one deferred discard. Cleanup failure is logged without reverting the saved
preference. When enabled, Silero may segment eligible HTTP-style providers at
pauses and skip confirmed silent sessions. Live Soniox relies on its native
semantic endpointing; Meeting Smart Turn is independent. When a native stream
such as Deepgram or ElevenLabs still needs an explicit final commit at hotkey
stop, Scriber's recording-wide protocol gate pushes the final
`VADUserStoppedSpeakingFrame` without loading Silero. Scriber's current Mistral
Live Mic option is displayed as Mistral Segmented and belongs to the cloud
async/segmented/batch bucket because
it is a segment-finalized Voxtral transcription path; the bundled
Pipecat runtime does not expose a Mistral realtime service. If an installed
configuration still points `SCRIBER_MISTRAL_RT_MODEL` at Mistral's
realtime-only model, Scriber maps that segmented live path to the configured
Voxtral transcribe model instead. Groq is likewise a segmented upload route,
not a native realtime stream. Both buckets remain ordered by displayed error
rate. The current-provider card reads exact effective model names from the
backend; APIs without a selectable model are identified as provider defaults.

AssemblyAI is exposed as both a direct async/batch provider and a realtime
Pipecat provider. Both default to Universal-3.5-Pro. The async adapter sends
the configured model through AssemblyAI's `speech_models` field; the realtime
path uses Pipecat `AssemblyAISTTService.Settings` when available, filters
settings by the Pipecat 1.14 signature, and fails visibly if an older runtime is
present. Soniox, ElevenLabs, Deepgram, Gladia, OpenAI, and Speechmatics live
factories use the same Pipecat `Settings` contract instead of deprecated
`InputParams` or `LiveOptions` compatibility paths. Speechmatics live runs on
Speechmatics Agent STT (`wss://eu2.rt.speechmatics.com/v2/agent`, model
`linden-1`), the only realtime endpoint Pipecat 1.10+ supports. Scriber sets
server-side turn detection (`TurnDetectionMode.VAD`) because it attaches no
local VAD to native streams, and keeps the speaker template plain (`{text}`)
unless a diarized file run asks for labels.
Custom buffered STT services use Pipecat `STTUpdateSettingsFrame.delta`
objects, initialize complete `STTSettings` (`model` and `language` included),
and use the explicit `AIService` lifecycle so terminal audio is flushed before
an `EndFrame` is forwarded. This contract also applies to Scriber's Mistral,
Azure MAI, and ONNX service implementations; leaving those fields `NOT_GIVEN`
creates Pipecat runtime warnings and ambiguous updates.
Modulate realtime sends raw binary audio and the provider-defined empty text
frame at EOS, accepts only finalized `utterance` messages, and waits for
`done`. Its aiohttp connection intentionally has no client heartbeat, matching
the provider example and avoiding aiohttp's half-heartbeat PONG deadline during
finalization. A dedicated 30-second final-response timeout bounds the provider
wait; the outer pipeline stop allows 40 seconds so timeout ErrorFrames and
WebSocket cleanup are not cancelled at the same instant. Content-free lifecycle
diagnostics record byte/message/final counts and elapsed timings, never audio,
transcript text, credentials, or authenticated URLs.
Pipecat's `local-smart-turn` extra is intentionally not installed because its
Torch/Torchaudio/Transformers dependency chain conflicts with the standard
ONNX-only local-runtime footprint. The lightweight bundled ONNX
`LocalSmartTurnAnalyzerV3` import stays available without the removed
`UserIdleProcessor`; Silero remains the bundled VAD path. Pipecat analyzers
are processors rather than transport parameters: live input runs through an
explicit `VADProcessor`, the optional segmented-HTTP gate remains between VAD
and STT, and native realtime providers do not attach local SmartTurn. Startup
warming keeps at most one unclaimed analyzer of each type; claiming transfers
it permanently to one recording, and cleaned mutable analyzers are never reused. When warming
is enabled, session teardown schedules a background refill with brand-new
instances so later hotkeys retain the warm-start benefit.

The Settings page has a dedicated Meetings section. It snapshots the selected
final STT provider, analysis model, Smart Turn, LocalVQE v1.3, automatic-analysis, and
audio-retention defaults into each new meeting. Final STT choices expose the
exact model plus native timestamp and diarization capability; changing a
default never mutates an existing meeting's pipeline snapshot.

Soniox async/direct live finalization encodes buffered PCM as WebM/Opus by
default and uploads it once with `audio/webm`. Soniox supports that format.
When local WebM encoding fails, Scriber may create WAV locally before upload;
an API error must not trigger a second full-audio upload in another format.

On Windows, the backend event loop suppresses only the known Proactor cleanup
callback carrying `ConnectionResetError`/WinError 10054 from
`_ProactorBasePipeTransport._call_connection_lost`. All unrelated loop errors
still flow to the previous/default exception handler. This prevents harmless
post-session disconnect noise from growing logs without hiding provider or
pipeline failures.

The standard sidecar keeps runtime support for the shipped cloud/external
providers exposed in Settings, but the dependency boundary is explicit. The
standard build bundles the CPU ONNX local-ASR runtime through `onnx-asr`. ONNX
is the only local STT provider exposed in Settings; full NeMo/Torch remains
excluded from the standard sidecar because it would dominate installer size.
ONNX file jobs decode media to mono PCM and feed the buffered service in
bounded 30-second chunks; Live Mic uses five-minute chunks. Each completed
chunk ends in the quietest 100 ms of its last 10 seconds, and the terminal
frame flushes the remainder. File jobs emit one final transcript frame per
chunk, a dictation joins them into one after stop. This path does
not rely on the removed Pipecat transport-level VAD hook and does not discard
earlier audio from long files or dictations when the buffer limit is reached.

The optional `cohere-transcribe-2` entry uses its own Q4 decoder through the
same `onnx_local` provider. `src/cohere_model.py` maintains the revision and
digests. `src/cohere_transcribe.py` resamples audio in blocks, extracts features
with the packaged ONNX frontend and generates text locally. It splits long
buffers again into clips up to 30 seconds. File jobs use the model recorded
in their frozen route, so changing the live selection cannot redirect a
pending job to a different recognizer. An unavailable local model produces a
configuration error before recording. Local recognition cannot select a
remote fallback through the provider circuit breaker.
A cancelled session discards pending audio and signals a running Cohere
decoder at its next step. Live Mic starts loading an installed model while
the user speaks. If recording ends early, finalization waits for the remaining
load and decoding. The local provider session retains a model reservation
through the final flush without opening an HTTP session.
The German Primeline Parakeet model is offered through prepared ONNX artifacts
instead of exporting `primeline/parakeet-primeline` on user machines. The
`fp32` option uses the prepared `geier/deskscribe-parakeet-primeline-onnx`
Hugging Face repo, which publishes a DeskScribe ONNX Runtime package ZIP plus
manifest and checksum. Scriber downloads that package set, verifies the
SHA-256, extracts the required ONNX files into the local model cache, and loads
the extracted directory through the existing `onnx-asr` path. The smaller `int8`
Primeline option uses the trusted `Buttermilk03/parakeet-primeline-onnx`
Hugging Face repo, which provides ready `encoder-model-int8.onnx` and
`decoder_joint-model-int8.onnx` files for the same
`primeline/parakeet-primeline` source model. Scriber does not quantize this
model on end-user machines.
Google Cloud STT is packaged through `google-cloud-speech` plus Pipecat's
required `google-genai` namespace dependency and still requires Google Cloud
credentials for a Speech-to-Text project. Gemini 3.5 Transcribe is separate:
the async path uses Files API plus the Interactions API in
`src/cloud_async_stt.py`, while `src/gemini_realtime_stt.py` maps the dedicated
Transcribe Live WebSocket onto Pipecat interim/final frames and rotates sessions
before the provider's ten-minute ceiling. At Stop, ambiguous interim hypotheses
retain the full 15-second provider deadline: shared prefixes cannot distinguish
a revision from a separate utterance, and `generationComplete` describes model
output without correlating an input-transcription turn. A related revision
arriving after a final remains ambiguous and does not itself cause a terminal
timeout error; unrelated new speech still requires a final. This conservative
drain can delay subsequent insertion, but preserves late provider finals and
the controller's cross-session insertion order.
Both reuse the stored
`GOOGLE_API_KEY` used by Gemini summaries and post-processing so users can
configure the simple Google path with one Gemini API key. Gemini, Meta Muse
Spark, Cerebras, Celeris, and OpenRouter summarization/post-processing use
direct HTTP and do not require `google-generativeai`; OpenRouter STT reuses that
same stored key through the separate fixed-model audio-transcriptions adapter
described above. Meta Muse Spark 1.3 uses the OpenAI-compatible
`https://api.meta.ai/v1/chat/completions` route and `MODEL_API_KEY`. The standard
tier does not use prompts or responses to train Meta models; the explicitly
labelled Contributor tier may use both to improve future Meta models and is not
recommended for sensitive or confidential content. Exact persisted Muse Spark
1.2 selections, including stored Meeting analysis selections, migrate to the
corresponding 1.3 tier without changing historical analysis output or model
provenance. Direct Celeris calls use
the fixed `https://inference.celeris.ai/celeris-1/v1` route and conservatively
partition File, YouTube, and Meeting inputs below the 8,192-token context
ceiling. Its explicit generic-generation budgets remain quantized to 256-token
steps. Direct Cerebras calls use
`cerebras/gemma-4-31b`, which is the live post-processing default. Most
OpenRouter summary fallback models are sent with `:nitro` variants. The built-in
GLM route is `z-ai/glm-5.3-flash:nitro`; exact persisted GLM 5.2 built-in
selections are migrated to it. Settings also accept one validated canonical
OpenRouter `author/model` code for summaries and primary post-processing. The
canonical code remains visible and persisted in the existing model setting,
while the request boundary applies `:nitro`; URLs, extra path segments, and
unsafe characters are rejected. `cerebras/*` remains a direct Cerebras route
rather than being reinterpreted as OpenRouter. `openai/gpt-oss-120b` keeps explicit OpenRouter
provider ordering through `baseten,cerebras` when selected. OpenRouter remains
the automatic cross-provider summary fallback when an OpenRouter key is
configured. File, YouTube, and Meeting summary transports omit provider
`max_tokens`, `max_completion_tokens`, `max_output_tokens`, and
`maxOutputTokens` fields across every supported summary provider. The model
therefore chooses the response length. Native provider truncation signals such
as `length`, `MAX_TOKENS`, or an incomplete Responses API status remain
fail-closed: partial output is discarded and never persisted as a completed
summary.

New File and YouTube summaries use a model-independent semantic HTML contract
appended after the editable content prompt. The contract favors a stable
editorial brief: an overview followed by real topic sections. The opening
snapshot is optional and content-driven: a list has no fixed item count, a
definition list is used for genuine label-value facts, and neither is emitted
when it would only repeat the article below. Lists, definition lists, and tables
are used only when the source structure warrants them. The backend
normalizes and allowlist-sanitizes the fragment before storing it with
`summaryFormat=html`; an empty, truncated, unbalanced, or ambiguous result, or a
fragment without complete sibling `section` roots and the required first `h2`
title plus `p` standfirst, fails instead of being recorded as a completed
summary. Safe single-fence, plain-preface, Markdown, and leaked reasoning drift
is normalized locally. When an OpenRouter model still violates the document
contract, the next configured OpenRouter candidate is tried within the same
summary operation. The WebView applies a second DOMPurify boundary. Model CSS,
classes, ids, scripts, arbitrary attributes, links, and document wrappers are
never trusted; URL labels remain plain text. Scriber supplies the warm paper,
ink, and clay presentation through dedicated light/dark CSS tokens. Existing
Markdown summaries continue through the legacy renderer. On the first start of
an installation without `summarizationPromptMigrationVersion`, Scriber replaces
the previously stored prompt with the current neutral content prompt and writes
the versioned marker in the same `settings.json` snapshot. Version 1
intentionally also reset prompts customized before that marker once because
they could still demand Markdown. Version 2 replaces only the byte-exact stock
v1 prompt to remove its fixed five-takeaway bias; prompts edited after v1 remain
authoritative. The migration persists `settings.json` only and cannot rewrite
`.env`.
OpenAI live STT uses Pipecat's OpenAI Realtime STT service plus the explicit
`openai` SDK and `websockets` dependencies; OpenAI async/batch uses the direct
Audio Transcriptions HTTP adapter. Groq STT uses Pipecat's `groq` SDK
dependency. Since Pipecat 1.12 sentence boundaries come from the embedded
`sentencex` rules, so the backend no longer bundles NLTK or Punkt data.
Gladia live transcription still uses Pipecat's Gladia service with a small
Scriber stop wrapper that runs the base STT stop hook without disconnecting,
sends `stop_recording`, waits briefly for a final transcript, and only then
disconnects the websocket. `gladia_async`, file, and YouTube
transcription use Gladia's pre-recorded HTTP upload/polling API directly to
avoid empty live-WebSocket finalization for complete files.
`deepgram_async`, `openai_async`, `gemini_stt`, and
`speechmatics_async` are implemented as direct HTTP/batch adapters in
`src/cloud_async_stt.py`; the Speechmatics batch path intentionally avoids
adding the separate `speechmatics-batch` SDK to the standard sidecar. Build-time
runtime import checks cover the offered standard provider modules, and the
footprint analyzer rejects unused provider SDKs if PyInstaller pulls them back
in. The runtime import gate verifies both provider imports and the exact
`pipecat-ai==1.14.0` distribution version so stale sidecar caches cannot pass.

## Media Boundary

Media work is centralized around resolved ffmpeg/ffprobe tools:

1. Explicit tool environment variables.
2. `SCRIBER_MEDIA_TOOLS_DIR`.
3. Bundled app-root media tools such as `tools\ffmpeg`.
4. System `PATH`.

Profile B is the standard Windows release media-tool build. It keeps Scriber
requirements such as MP3, WebM/Opus, AAC/Opus/MP3/FLAC/ALAC decode, stdout PCM,
raw `s16le`, `file` and `pipe` protocols, required demuxers/muxers, and local
media workflow support while excluding unrelated network/GPL/nonfree/hardware
stacks.

## Removed Legacy Desktop Runtime

The legacy Python UI and tray code is removed. `src/main.py` contains only a
compatibility notice that directs source users to the Tauri desktop runtime.

New desktop lifecycle features should be implemented in Tauri/Rust when they
belong to shell ownership, or in the Python backend when they belong to app
state, provider work, persistence, or recording state.
