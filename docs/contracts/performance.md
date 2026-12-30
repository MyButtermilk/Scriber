# Performance contracts and measurement history

Already implemented and should not be regressed:

- Lazy STT provider imports.
- Frozen-backend size pruning keeps PyInstaller `Analysis(optimize=0)` and real
  assertion execution, then recursively removes only compiler-owned docstrings
  from the retained code cache. Preserve pycparser/PLY grammar docstrings as
  executable parser data. Preserve the Deepgram `listen.v1` runtime
  allowlist and the exclusions for unused Deepgram surfaces, OpenAI SDK
  Realtime/Conversations/Webhooks implementation modules, and synchronous grpc
  helpers. The frozen gate must initialize every supported provider path, reject
  representative pruned imports, and exercise Pipecat's sentencex
  segmentation without NLTK.
- The Windows frozen backend uses the validated
  `numpy-2.5.5+scriber.noblas.1` wheel through a work-root-local,
  PyInstaller-child-only overlay. Keep wheel/lock/validator in both the internal
  runtime key and the normalized CI runtime key, while leaving requirements,
  wheelhouse, pip-store, and build-venv identities on public NumPy `2.5.5`.
  The spec must fail closed on wheel path, import origin, version, metadata, and
  licenses; the frozen import probe must reject any external BLAS/LAPACK
  configuration or retained OpenBLAS file. SmartTurn may use only the pinned
  fixed-matrix ONNX adapter already backed by the bundled ONNX Runtime, with
  complete feature/probability parity and German recognition gates. H16 upgrade
  cleanup uses exact obsolete filenames plus a non-recursive empty-directory
  removal; never replace it with wildcard or recursive `numpy.libs` deletion.
- Backend startup must not read data in proportion to the library. Compare
  search-index rowids through `_docsize` and covering indexes, find rows of older
  versions and interrupted imports through their partial indexes, and leave the
  full id comparison to `verify_search_index()` in the delayed maintenance task.
- Construct the controller without hashing the local-polishing runtime.
  At cold start, hash the packaged files while copying them into one private
  directory. Both Vulkan probes and the server share that copy. Verify it
  again before each process starts.
  After the last runtime check, hash the GGUF once and verify its file
  identity immediately before launching the server. Keep this disk work
  off the event loop.
- The frozen launcher redirects bytecode of the application layer to
  `bytecode-cache/<manifest digest>` in the data directory. Never write or ship
  `.pyc` files inside `backend/app`; its file set must match the manifest exactly.
  Application-layer verification scans `backend/app` in one `os.scandir` pass,
  rejecting symlinks and reparse points, hashes verified files across up to four
  worker threads, and overlaps `platform.uname()` and `mimetypes.init()` with
  validation before joining `mimetypes` ahead of `aiohttp.web_fileresponse`.
  `enforce_runtime_policy_if_configured()` skips re-hashing `python315.dll` only
  when `validate_packaged_runtime_policy()` already validated the same manifest
  and supervisor environment in the current process.
- Return free database pages with SQLite's own `VACUUM`, never by replacing the
  file. It blocks writers for seconds, so run it only for large gains, without
  active work and after five minutes without input, and stop when that changes.
- The WebSocket route closes its connections on shutdown. Otherwise aiohttp waits
  for the open window until the shell kills the backend before its stores close.
- `hot_path_metrics` stores one offset per marker. The API still returns every
  pair; do not persist the expanded pairs again.
- History and search lists must not read transcript bodies. Select the page from
  `idx_transcripts_type_created_at`, then read list columns through the covering
  `idx_transcripts_metadata`; add every new list column to that index. Punctuation
  search reads the indexed text once and falls back to the transcript only for
  missing or mismatched index rows.
- Renew prewarmed provider sockets at three quarters of the pool keep-alive, only
  while a dictation records. Use the empty, unauthenticated OPTIONS request, stop
  before provider finalization, and wait a full interval after a failed renewal.
  A configured endpoint can hold secrets in its address: prewarm only its host,
  skip it when it carries a user name or password, and send no cookies.
- Give the close of a streaming socket one total limit. aiohttp starts its own
  limit again with every frame that arrives.
- Start child processes that belong to a running dictation outside the event loop.
  The capture-time encoder owns its FFmpeg launch and pipes on one thread per
  recording. The loop only appends PCM to a bounded queue. That thread reaps its
  child, also when the launch returns only after stop. After stop, wait at most
  three seconds for the encoder: the shortest stop budget is twelve seconds and
  must still hold the PCM fallback and the provider. A block that the encoder
  did not take ends the candidate: a recording with a gap must never be
  uploaded. Encoded speech and the files of one provider upload live in
  `scriber-capture` below the temporary directory. Remove leftovers by their
  exact name and age, during startup maintenance and after a recording.
- Do not write Pipecat's DEBUG records or a third copy of the log during normal
  use. An explicit `SCRIBER_LOG_LEVEL` restores both.
- Cached VAD/analyzer setup. Keep `SileroVADAnalyzer`, `LocalSmartTurnAnalyzerV3`,
  and `onnxruntime` lazy in `src/pipeline.py` so cloud-only live dictation and
  Always-On warmup do not load ONNX Runtime or wake the discrete GPU unless VAD,
  Smart Turn, local ASR, or Voice Library is actually requested.
- Live Mic admission looks up the single open Meeting through the existing
  partial unique index. Keep this query independent of finished history size.
- Live Mic teardown shuts down session VAD executors and breaks processor links.
  Leave cyclic collection to Python. A full heap collection on the event loop
  delays insertion and any replacement recording.
- No-client WebSocket broadcast fast path.
- About 60 Hz audio-level throttling.
- Canonical activation-to-visible-text tracing with separate hotkey/button
  origins, externally observed visible-text completion, primary/secondary KPI
  helpers, and p50/p90/p95/max/variance/failure-rate aggregation for controlled
  provider replay evidence.
- Use `OverlayCanvas` for frame scheduling and canvas sizing. Measure on
  mount and resize. Keep per-frame coordinates out of React state. Preserve
  reduced-motion rates and wake the idle visualizer on renewed activity.
- Buffer transcript appends. Metadata reads must keep the preview bounded
  without joining the entire transcript. Build the transcript search index
  only for a nonempty search and reuse it while the blocks stay unchanged.
  An omitted offset map must still produce exact UTF-16 highlights.
- A local-polishing check runs between the model and the insertion. Wrap each
  public check in `remember_scans` so it scans a text once, and drop the results
  when the check ends. Dictated text must not stay in a module-level cache.
- Work on a whole transcript must grow linearly with it. Assign speakers through
  `_TurnLookup`, off the event loop, with the same result as a scan of all turns.
- Timed file stitching retires only the sorted prefix ending strictly before
  the next part. Preserve conservative overlap evidence, speakers and warnings;
  compare changes with the frozen reference in the merge diagnostic benchmark.
  Keep two alignment score rows and byte-sized traceback moves, without
  truncating difficult overlaps. Tests bound timestamp reads and traced memory.
- Summary contents navigation reuses heading elements and reads current
  geometry with binary search for ordinary block headings. Preserve the linear
  fallback for tables/snapshot grids and refresh references on summary changes.
- Saved Meeting playback reuses `createReviewPlaybackLookup` per segment
  snapshot; preserve canonical/alignment/start-time priority and stable ties.
  Do not build the interval index for live previews without saved playback audio.
  Keep transcript edit/undo callbacks and virtualizer item keys stable, and
  avoid whole-transcript scans on playback ticks. `Meetings.test.tsx` gates zero
  row renders within an unchanged active segment; the timeline tests gate at
  most 64 timestamp reads per seek on 12,000 overlapping synthetic segments.
  `npm run benchmark:meeting-review` reports informational CPU timings and
  index construction cost; it is not an installed Windows latency claim.
- Settings renders persisted values independently of microphone discovery and
  native autostart. Preserve shared bootstrap requests, cache expiry, generation
  guards, and in-flight detachment on invalidation; late peripheral results must
  not overwrite user edits or notify after unmount.
- Settings keeps custom vocabulary, the summary and live-cleanup prompts, and
  both custom OpenRouter model codes in `lib/text-draft-store.ts` stores, not
  page state. A keystroke renders only its field. Loads, resets, rollback and
  canonicalization write the store; blur saves and "Use" read it. Vocabulary
  autosave and localized-default prompt replacement subscribe to their store
  with the former debounce/recheck semantics. Tests require zero page-wide
  tooltip renders while typing.
- The Visualizer-bars Settings control owns drag state and its saved-value
  reference. Commit through the existing Settings write queue. Failed earlier
  writes must not overwrite a newer draft, and reverting to the saved value
  behind an outstanding write must still persist that revert.
- `VirtualTranscriptHistory` is memoized; Live Mic/YouTube/File must keep both
  row-render callbacks and next-page callbacks stable across unrelated inputs.
  Include all row-visible action state in callback dependencies. Preserve
  internal scroll/resize updates, replacement data, locale and layout changes.
  Reuse Live Mic's calendar groups for unchanged rows across pagination and
  grid repacking. Invalidate the groups on a new local day or locale change.
- Live Mic hydrates `/api/state` once on route re-entry because the shared
  WebSocket does not replay its initial snapshot. Newer lifecycle and transcript
  events fence stale responses. Preserve completed text on idle snapshots and
  clear it when a new session starts, including an explicitly empty transcript.
- Live Mic interim text, elapsed time, status and warnings stay inside the
  memoized `LiveMicStage`; history query, search and cards stay in the page.
  The stage receives only the history refresh callback for a finished session.
  The command palette and recorder share the settings cache. The bar count
  belongs to the classic overlay.
  Keep the recorder and microphone position stable across normal start and
  stop. A wrapped provider name takes space from the scrollable transcript
  preview. Explicit expansion and warnings can still enlarge the card.
  Manual transcript scrolling pauses following until the user returns to
  the bottom, jumps to the latest text, or starts a new recording.
- Section signs (`Frontend/client/src/signs/`) show the level events of the
  running session on one canvas per stage. They open no device, read no layout
  per frame and never re-render the page. Build a sign's geometry once per
  string density and share it. Match the visible canvas to the display pixel
  size up to 3× CSS resolution. Observe its physical box where available.
  Recheck pixel density on window focus and pointer entry so display changes
  need no polling. Resolve fine strokes in exact 2:1 passes before
  compositing. Reuse up to two detached buffers per sign, each capped
  at 2.5 million pixels. Use display pixels for engraving density and CSS
  pixels for the reach of a pluck. Hover on the strings or brass runs on the
  same frame loop and settles under a stationary pointer. It never advances
  job progress. Levels wake `SignPlayer` only while the sign listens, a closed
  sign comes to rest without swinging past it, and hidden or offscreen signs stop
  and forget what they heard. An unchanged level or progress value must not
  repaint. Cap the drawing at 60 frames per second. Reduced motion keeps every
  position and size and shows the level through brightness alone. A sample
  from before a pause or an offscreen time must not appear afterwards, even
  while its source still holds it. A contrast theme replaces the colors.
  `signs.test.ts` and `SoundSign.test.tsx` guard these limits.
- The Meetings page owns each note queue, pagehide flush and autosave delay
  without subscribing to drafts; `MeetingNotesEditor` subscribes through
  `useMeetingNotesAutosaveSnapshot`. Restart the delay only when draft text or
  dirtiness changes, as the former render-driven effect did. The page-owned
  chat question is a draft store read by `MeetingChatComposer`; Meeting
  switches and successful answers still clear it, view switches keep it.
- Meeting transcript rows keep separate memo boundaries. Pass draft/saving
  state only to the affected row, and keep playback callbacks independent of
  unrelated detail changes. The page-local display projector consumes immutable
  segment snapshots and a stable label resolver; change resolver identity when
  speaker metadata or locale changes. Its positional fast path and weak-key
  fallback must preserve text, timing, revision, speaker and locale updates.
  Tests bound row formatting and new display objects; benchmark CPU timings
  remain informational and include the initial projection cost.
- Debug Console keeps virtualizer key callbacks and level counts stable for
  unchanged log snapshots. Memoized log messages receive stable copy callbacks
  and row-local feedback; serialize raw structured JSON only when opened.
- Paginated transcript endpoints and virtualized history lists.
- Shared history virtualizers and the Live Mic/YouTube/File callers keep stable
  item-key functions. Scrolling must not reconstruct every loaded row's key.
  Bound the history viewport on narrow windows too. The transcript reader
  retains document scrolling below 768 px. Returning from a history card
  resolves the saved ID to a virtual row once, then lets the virtualizer
  keep the row aligned as the items above it are measured. Keep this lookup
  out of ordinary scroll and typing paths. The browser entry stores only
  the card ID and vertical offset. Clearing a query clears its URL parameter
  immediately and pending search results remain inert.
  Completed summary renderers skip unrelated UI updates but invalidate when
  content or locale changes. Intl formatter caches are bounded to 32 instances
  per kind, retain no rendered text, and reset date formatters on window focus.
- Idle settings/device, active-Meeting, and history preloads are independent;
  keep history requests sequential/frame-yielded, forward query abort signals,
  and suppress late settings publication after cancellation.
- Transcript history indexes include the ID tie-breaker and status for ordered,
  covering reads. Migrate only their app-owned definitions once. Punctuation
  search reuses FTS visible-summary text with a fallback for missing/mismatched
  index rows. Preserve literal substring semantics and hidden-HTML exclusion.
  Infer the total from an incomplete final page only when the offset is zero
  or a row was returned. Empty pages past the end still need an exact count.
- Metadata-only transcript saves compare the real indexed projection under the
  parent write transaction and skip unchanged FTS rewrites. Preserve missing/
  stale-row repair, summary-format semantics and rollback on projection errors.
- Podcast workers share one serialized SQLite writer until the service drains.
  Keep the episode claim and transcript ID reservation in one transaction.
  Read the library on independent connections. Release the writer lock before
  downloads, transcription, summaries, notifications and file cleanup.
- Upload patches that change no field keep snapshot identity and do not notify
  subscribers. Preserve the server-processing transition after rounded 100%.
  File intake owns progress updates. The queue subscribes to the unfiltered
  file pages so Stop stays available during history searches. While the filter
  is empty, both sections share the same query. Partition only on history
  data changes, never on upload progress or clipboard feedback.
- Meeting detail assembly validates existence once and reuses its SQLite
  connection for related collections instead of repeating helper lookups.
- The native 10-ms Meeting Mic/System/AEC relay reuses decode, clean-output,
  downsample, and encoded PCM scratch buffers across frames.
- Meeting checkpoint payload growth is linear/bounded through schema-v3
  base/delta compaction and pruning; do not restore cumulative snapshots.
  Use the checkpoint index to locate a candidate base. Recheck its hashed
  bytes and retain full validation when the transcript changes. Preserve the digest
  and recovery of all three tracks. Measure logical row changes separately
  from physical writes with `scripts/measure_meeting_recording.py`.
- Build LocalVQE's GGML with its bundled F32 matrix kernels and the row copy in
  `im2col`. CMake must stop when the pinned source no longer matches.
- Reuse the LocalVQE compute pool for a whole session with idle polling
  disabled. Keep frame and hop lengths, the native fallback and pinned
  output comparisons intact. A buffered pipe read can consume a header
  and body together. Short reads, terminal packets and partial writes must
  preserve all samples or surface a capture error.
- Subscribe visible Meeting meters to bounded samples and the compact
  recording indicator to activity only. Each Meeting trace starts flat and
  follows only its own meter. In the sign, one ring follows the microphone and
  the other the system audio; neither input moves the ring of the other. The
  rings return to rest on pause, missing samples or silence. On returning to
  the Meetings library during a recording, reuse the status pill's 1 Hz
  presence samples without requesting a full meter stream. Hidden pages can
  suspend meter events, playback indexing and UI updates. Reconcile transcript
  and state changes on return. Never apply the UI sample rate to recorded or
  live PCM.
- Long Meeting analysis is chunk-budgeted, concurrency-limited, hierarchically
  reduced, and persistently cached. Meeting finalization renews its durable
  lease, applies duration-scaled provider budgets, and deduplicates cross-track
  echo with a timeline sweep instead of all mic-by-system pairs. Voice Library
  clips are decoded in batches; never decode a whole track for them. One clip
  without samples must not cost the other speakers of its track.
- Coalesced `history_updated` events.
- Live Meeting `meeting_segment` merges are linear: one scan plus binary-search
  insertion, with the stable full sort only for unsorted input or comparator
  ties. `meeting-segment-merge.test.ts` proves equivalence with
  replace/append-then-sort and holds a deterministic `startMs`-read ceiling
  for a 3,000-event stream; lower that ceiling when work drops, never raise it
  to admit a regression.
- Meeting library rows prefetch detail after 150 ms of sustained pointer or
  keyboard-focus intent, with the query's own 30-second stale time. Keep one
  speculative request active, cancel unused owned requests on leave, and retain
  requests adopted by navigation or observed elsewhere. Never cancel an existing
  consumer's request or prefetch the selected Meeting or one pending discard.
  A speculative response must retain cache updates received while it was in
  flight, including live segments and edits, instead of restoring its stale snapshot.
  Review matching uses one pass; build the membership set only for active
  filters and reuse visible rows for timeline matches. Unfiltered previous/next
  navigation still needs the ordered IDs.
- Chunked/offloaded upload writes and export/cleanup work where practical.
- JobStore and latency metrics store connection reuse.
- App-owned aiohttp provider connection reuse with DNS caching and bounded
  privacy-safe connection/chunk timing.
- Provider-aware file preparation preserves allowed compressed originals,
  prefers MP3 for new batch encodes, and records its exact
  format/capability decision before upload; generated derivatives are cleaned
  without becoming canonical source evidence. Long-MP3 part planning scans
  clean MPEG Layer III frames to bound candidate windows and verify copied
  parts without spawning per-part ffprobe or throwaway copies, failing closed
  to FFmpeg/ffprobe near limits or on any non-standard frame.
- CORS origin decision cache.
- Only the tab that opens first loads before the first frame. The other primary
  tabs (Live Mic, Meetings, YouTube, File, Podcasts and Settings) load right after
  it, one per idle period (`preloadPrimaryRoutes()`). A click on a tab that is
  still loading keeps the current page on screen until the new one is ready, so
  do not restore route-level Suspense blanks. `vite.config.ts` fails the build
  when the startup code of the main app, tray or overlay exceeds its size budget.
  `Frontend/scripts/startup-chunks.ts` traverses static output imports once per
  graph walk, counts shared code once and reports a cycle with its import path.
  Dynamic imports stay outside the initial graph. The 1,110 kB German Live Mic
  budget includes the workspace dictionary and the page's unique CSS assets.
  The shell forwards file match events through `lib/file-match-events.ts`.
  The upload store registers its handler synchronously when first imported.
  Before that point there are no pending matches to update. Keep this event
  path synchronous so a completion or deletion can overtake a duplicate check.
  Check other entry routes separately when deferring strings to a later page.
  Backend readiness follows successful health and session checks. The diagnostic
  acknowledgement runs independently and can retry after failure or reconnect.
  `AppLayout` must use the existing Wouter router and must not wrap routed
  children in a second keyed Router that remounts the page on every tab change.
- Render an already loaded module directly instead of through `React.lazy`, which
  suspends once more and then keeps its fallback for 300 ms. This applies to the
  main app in `main.tsx` and to the transcript reader and Debug Console, whose
  code is preloaded after the primary tabs. The command palette follows the same
  rule and loads first, because Ctrl+K gives no hint in advance. Keep `lazy` for a
  page that has not loaded yet and for a failed import, which must reach the error
  boundary.
- Opening a modal must not restyle the page behind it. `useBackdrop()` keeps
  Radix from switching inherited `pointer-events` on the body while our own
  backdrop covers the page, and `index.css` registers the scroll lock's custom
  property as not inherited. Menus and selects have no backdrop and keep
  the Radix behavior.
- Hide the row of a finished transcript as soon as its deletion is confirmed,
  through `lib/hidden-transcripts.ts`. Leave the query cache unchanged, so a late
  read cannot bring the row back and a refused deletion restores it. A running
  job stays visible as busy until it has stopped.
- Read a transcript ahead after the pointer or focus rests on its row for 150 ms,
  or at once on press. Crossing a history must not request every row.
- End `:has()` rules on the scroll viewport in a class, not a bare `div`, `span`,
  `p` or `*`. Chromium otherwise restyles every such element in a long transcript
  after each change. `stylesheet-invalidation.test.ts` checks all stylesheets.
- Frontend Motion packages stay on a React-19-compatible release. The real
  browser smoke treats `element.ref` compatibility warnings and blank samples
  during primary-tab switching as failures.
- The compact active-Meeting response used by the global pill/idle preloader
  and the paginated Meeting library have different TanStack Query cache shapes.
  Keep the flat `['/api/meetings']` key separate from the infinite
  `['/api/meetings', 'history']` key, and project Meeting WebSocket state into
  both. Sharing one key crashes the Meetings tab when idle preload wins the
  mount race.
- The global active-Meeting pill and idle preloader call
  `/api/meetings?limit=1`. `activeMeeting` is returned independently of the
  history page, so increasing that limit only transfers unused Meeting rows at
  every startup and tab preload. Only explicit navigation intent for Meetings
  warms the first page of a cold library, using its separate infinite query.
  Avoid refetching previously paged history on hover. The bar stops its timer while the matching detail
  owns the controls. Both routes use one mutation key, including across route
  changes. Keep the speaker confirmation count visible while its panel is
  closed and mount the individual assignment controls only on demand.
- Layered backend caches avoid PyInstaller when only application code changes.
  `build\tauri-sidecar-runtime-cache` contains the stable frozen Python runtime
  plus exact file-integrity metadata and the stable QuickJS wrapper quartet;
  yt-dlp is part of the frozen Python package set rather than a media executable;
  tracked current `src` files are staged separately under `backend\app` with a
  concrete-version manifest. The full sidecar key uses media-tool content
  hashes instead of timestamps. Both the internal manifests and
  `scripts\ci\write_release_cache_keys.ps1` use
  `packaging\backend-sidecar-output-contract.json` instead of hashing the whole
  sidecar orchestration script. Bump that contract revision whenever builder
  behavior can change frozen backend or bundled-media bytes without changing a
  hashed source/spec/requirements/tool/flag input. Do not bump it for logging,
  timing, or parallel-process orchestration changes.
- Keep the runtime and application identities distinct. The expensive runtime
  key excludes `src`; the application and full-sidecar keys include the exact
  concrete version. The outer GitHub workflow fingerprint is an additional
  cache-source binding and must never be treated as the builder's inner runtime
  key or retroactively attached while validating a restored cache.
- Use ordinal path order for the backend's tracked application files, runtime
  Python files and media DLLs. PowerShell 7 and Windows PowerShell 5.1 collate
  punctuation differently. Hash one application manifest per build and reuse
  it for the complete sidecar key. Normalize line endings for text inputs,
  including `.gitkeep`, while preserving byte-level checks on staged files.
- Target-current sidecar metadata that skips restoring/copying the backend tree
  when `target\release\backend` already matches the current cache key and
  release resource flags.
- Rust audio sidecar hash cache that avoids recompiling when inputs are
  unchanged. `native/scriber-audio-sidecar` owns the independent worker version
  and PE resources; it compiles the existing audited audio source modules.
  App-version changes must preserve this finished product. Source, dependency,
  worker-version, toolchain, and resource changes still invalidate it. Tauri
  bundles the validated worker as an external binary and must not rebuild it as
  a desktop Cargo target. GitHub release builds keep
  `build\rust-audio-sidecar-cache` in a separate Actions cache from the Python
  backend sidecar cache so Python/backend changes do not force an audio sidecar
  executable rebuild.
- Release workflow cache keys normalize app-version-only files before hashing
  dependency/build caches, so patch version bumps do not invalidate frontend,
  Rust, or backend scratch caches without real input changes. Exact
  version-bearing outputs are excluded from this rule: composed backend and
  Tauri app must change, while audio retains its own worker version. The main Rust release key still
  includes real Tauri shell inputs such as `tauri.conf.json`, capabilities, and
  icons.
- Frontend dependency reuse in GitHub release builds is two-layered: restore
  `Frontend\node_modules` first, then restore the explicitly keyed npm package
  store only when that stronger cache misses. `actions/setup-node` must not
  eagerly restore the same package store on a hot `node_modules` path. Quality
  Gates (`frontend` and `python-real-browser`) share the composite
  action `.github/actions/setup-frontend-deps` with a version-normalized
  `scriber-frontend-quality-node-modules-v1-*` cache (published only on
  canonical `main` pushes by `frontend`, validated via
  `Frontend\node_modules\.package-lock.json`, with `npm ci` fallback). Cache
  maintenance retains one active generation per rolling family, including both
  `scriber-frontend-quality-node-modules-v1-*` and
  `node-cache-Windows-x64-npm-*`.
- `Python full suite` runs as four deterministic duration-weighted whole-file
  shards (`Python full suite (1/4)`–`(4/4)`) via
  `scripts/ci/shard_pytest_suite.py` (balancing by measured per-file durations
  with a Shard 1 headstart for its serial Windows host-profile smoke),
  planning from the file list and verifying partition completeness and
  disjointness before invoking `pytest -n 4 --dist loadfile`. The suite compares
  that list with pytest's own collection once. Rust quality checks run as two parallel jobs
  with independent compilation caches: `Rust desktop fmt, clippy, and tests`
  (`scriber-rust-desktop-quality-v1-*`, using a placeholder externalBin path so
  it never compiles the standalone audio worker, and no frontend setup, because
  debug Tauri builds embed no assets) and
  `Rust audio and LocalVQE fmt, clippy, and tests`
  (`scriber-rust-audio-quality-v1-*`, with no frontend dependency setup, running
  real `stage_audio_worker.mjs --profile debug` self-tests plus `scriber-localvqe`).
  All ten quality jobs are required in `scripts/ci/wait_release_quality_gates.py`.
  Shard 1 owns the serial Windows host profile smoke and main-only Python
  quality environment cache publication.
- `scripts/ci/plan_release_windows_path.py` probes the exact backend sidecar and
  exact Tauri app binary products concurrently over Keep-Alive HTTPS (while
  `scripts/ci/resolve_official_release.py` resolves `commits/main` directly
  over the same Keep-Alive client, `scripts/ci/verify_quickjs_wrapper_cache_asset.py`
  verifies the locked QuickJS wrapper asset over Keep-Alive with `gh` fallback,
  and `pre_tag_qualification.py` / `release_quality_source.py` parallelize
  independent Keep-Alive `run`+`jobs` reads while preserving every TOCTOU check). Signed tags without Authenticode select the
  two-runner cold split whenever both exact products miss so backend
  recomposition and Tauri compilation run on separate 4-vCPU runners without
  contention; `build-windows` polls cold products every 2 seconds and pipelines
  cold backend download and import during the Tauri compile wait so the final
  download transfers only the ~18 MiB Tauri binary pair, while
  `scripts/build_tauri_backend_sidecar.ps1` copies a validated backend cache
  entry directly into `Frontend\src-tauri\target\release\backend` in one pass
  without an intermediate `dist` copy. Single-runner tag fallbacks still export
  the passive `scriber-release-build-dependencies` snapshot after public release
  verification.
- `release-qualification.yml` binds reused canonical main quality directly in
  `qualification-contract`'s API-owned job name
  `Verify pre-tag quality contract (main <run>/<attempt>)` instead of spawning
  a separate sequential `reuse-main-quality` runner job, while
  `scripts/ci/pre_tag_qualification.py` retains backward compatibility for
  legacy `Reuse canonical main quality (<run>/<attempt>)` runs.
- The Windows quality and release jobs share the exact official interpreter
  under its original runner tool path. Only the full pytest lane on a canonical
  `main` push can populate this cache, before installing project packages.
  Bind it to the Windows image family, tool path and CPython input lock.
  Check the file inventory and the three pinned binaries before setup-python
  can run a restored interpreter. Preserve setup-python as the normal installer.
- For Python dependencies, prefer the finished backend sidecar, then the
  frozen runtime, then the virtual environment and wheelhouse. Use the pip
  package store only when all stronger products miss.
- GitHub Actions cache restore steps remain sequential within the release job.
  Only the disjoint Rust-audio, Rust-diarization, and FFmpeg internal-artifact
  fallbacks may overlap through
  `scripts\ci\restore_component_cache_artifacts_parallel.ps1`. Each child must
  use a private `GITHUB_OUTPUT` and a fixed destination. Keep Rust/main-target,
  backend, Python `.venv`, and Python wheelhouse restore/import paths serialized
  because they overlap destinations or form producer dependencies.
- `src/version.py` remains the leading app release version, but
  `Frontend\src-tauri\Cargo.toml` intentionally keeps a stable internal package
  version. `scripts\build_windows.ps1` writes a generated minimal Tauri release
  config overlay with the concrete app version and release-only overrides, and
  the Rust shell passes that value to the Python backend through
  `SCRIBER_VERSION`; do not restore per-release Cargo version churn.
- GitHub release builds set `CARGO_INCREMENTAL=1` and cache
  `Frontend\src-tauri\target\release\incremental` in the v2 Rust release cache.
- Release and quality workflows pin the `dtolnay/rust-toolchain` action by
  full commit SHA. Keep the Rust version and compiled-cache identity aligned.
  When changing toolchains, rebuild the cache and verify a warm run.
- `Frontend\src-tauri\Cargo.toml` keeps the shell library crate type to
  `["rlib"]` for Windows desktop releases and splits context-independent desktop
  shell logic into the workspace member crate
  `Frontend\src-tauri\crates\scriber-shell-core` (pointing at
  `Frontend\src-tauri\src\lib.rs`), leaving only the thin `desktop_entry.rs`
  (`tauri::generate_context!()`), `main.rs`, `minisign_verify.rs`, and PE
  resource `build.rs` inside `scriber-desktop`. Both `scriber-desktop` and
  `scriber-shell-core` compile at `opt-level = 2` via package profile overrides
  so external dependencies retain Cargo's default release `-O3` and build
  scripts / proc-macros stay at `-O0`. Keep the shell's incremental compiler
  sessions separate from the large, dependency-keyed Cargo cache. A new
  checkout can make Cargo invoke rustc again even on a version-only change.
  Let rustc validate and reuse individual work products. Never backdate
  sources, rewrite Cargo fingerprints or skip relinking the versioned app.
  Audio DSP and diarization remain in standalone
  crates with their own `Cargo.toml`.
  Do not restore Tauri mobile `staticlib`/`cdylib` outputs unless mobile targets
  are introduced; they create extra release library artifacts that do not help
  the NSIS updater build.
- Frequently changing YouTube player/client compatibility choices
  (`INNERTUBE_CLIENTS["tv_downgraded"]`, `_DEFAULT_PLAYER_JS_VARIANT`,
  `_DEFAULT_AUTHED_CLIENTS`) live in the checksummed application-layer module
  `src/yt_dlp_client_compat.py` (activated immediately after `backend/app`
  layer verification in `backend_runtime/launcher.py` and in
  `src/youtube_download.py`), while plugin disabling, the 20-class YouTube
  extractor allowlist, QuickJS wrapper bounds (`_bounded_ejs_input`), and
  Windows native `truststore` TLS stay frozen inside `backend_runtime/`.
- Official tag releases overlap installed-installer smoke verification with
  draft release sync/upload via the checked-in helpers
  `scripts/ci/start_installer_smoke_background.ps1` and
  `scripts/ci/join_installer_smoke_background.ps1`, and
  `scripts/ci/validate_installer_smoke_report.py` binds the smoked installer's
  recorded pre/post-verified `installerSha256` cryptographically to the
  downloaded GitHub draft candidate before publication.
- Cold Windows release producers and stdlib planners avoid redundant toolchain
  installs: `release-plan`, `prepare-tauri-cold`, and `release-qualification.yml`
  use the runner's preinstalled Python `3.15` minor series for stdlib helper
  scripts (keeping `SCRIBER_RELEASE_PYTHON_VERSION` explicit for frozen-runtime
  probing and builds), and `prepare-backend-cold` validates restored Rust audio
  and diarization sidecar caches (`-ValidateRustWorkerCachesOnly`) before
  deciding whether to set up pinned Rust `1.97.0`, restore Sherpa ONNX / shared
  Rust dependency caches, or mark rebuilt worker caches for publication. Both
  Rust worker rebuild paths enforce native Rust `1.97.0` for
  `x86_64-pc-windows-msvc`. `build-windows` restores the `nsis-3.13` Tauri
  bundler cache and `Frontend/node_modules` before waiting on cold producers so
  they overlap producer compilation, polls cold product readiness every 2
  seconds, and pipelines cold backend download and import while
  `prepare-tauri-cold` finishes.
- `-FastLocalInstaller` builds uncompressed installers with
  `-ParallelizeIndependentBuilds` by default.
  `Frontend\src-tauri\tauri.conf.json` defaults to efficient NSIS `/SOLID bzip2` compression (`SetCompressor /SOLID "bzip2"` in
  `installer-template.nsi`), while signed-tag production releases may set
  `SCRIBER_NSIS_COMPRESSION=zlib` for faster `makensis` packaging and 3–5×
  faster NSIS decompression during installed smoke and user updates while
  preserving explicit `bzip2`/`lzma`/`none` overrides.
- `scripts/ci/github_release_api.py` uses thread-local HTTP/1.1 Keep-Alive
  connections with zero-timeout socket liveness checks before reuse,
  per-request deadline enforcement across pooled sockets, loopback HTTP
  restricted to loopback-configured test clients, upload final-chunk holding
  until SHA-256 verification completes, and `Authorization` stripping on every
  asset-download redirect. `scripts/ci/wait_release_quality_gates.py`'s
  `gh_json()` reuses that Keep-Alive client when `GH_TOKEN`/`GITHUB_TOKEN` is
  set (falling back to `gh api` when an HTTPS proxy applies to
  `api.github.com`), and `sync_draft_release_assets.py` /
  `verify_github_release_state.py` upload and verify downloaded draft assets
  concurrently (largest-first, bounded workers) when backed by `GitHubApi`,
  preserving every exact-ID and SHA-256 invariant.
- `v*` tag releases require Tauri updater signing. Authenticode is optional
  until `SCRIBER_REQUIRE_AUTHENTICODE_SIGNATURE=1` is configured; that switch
  remains fail-closed for certificate, publisher, and timestamp evidence.
- Non-tag GitHub cache/warmup builds use `-NsisCompression none` by default to
  reduce packaging time and intentionally ignore `SCRIBER_NSIS_COMPRESSION`.
  Use `SCRIBER_NON_TAG_NSIS_COMPRESSION` only for explicit non-tag packaging
  experiments. The workflow records uncompressed artifact size but disables the
  compressed-installer size gate for `none` non-tag runs; signed `v*` releases
  must continue to enforce the normal size budget. Signed `v*` updater releases
  may use `SCRIBER_NSIS_COMPRESSION` after a measured size/time tradeoff.
- Evaluate changes to release compression or dependency caches using a fresh
  `build-timing.json` and `release-artifact-summary.json` from the applicable
  build. The [packaging handbook](../PERFORMANCE_AND_PACKAGING.md#installer-build-modes)
  records the signed compression sweep and warm-cache measurements.
- Release workflow Actions caches are backed by internal GitHub release
  artifacts for the Python virtualenv, Python wheelhouse, backend sidecar cache,
  main Rust/Tauri build cache, Rust audio sidecar cache, and FFmpeg Profile B so
  sibling tag builds can reuse heavy outputs even when ref-scoped Actions caches
  miss. The main Rust/Tauri release artifact supports a latest-prefix fallback
  only when Actions reports no matched key; a partial Actions restore must not
  trigger the 1.6-GB fallback. Ordinary `main` pushes do not run the full
  installer workflow. Cold Tauri producers export current missing Rust/frontend
  dependency snapshots after product readiness; a detached main-branch job
  verifies canonical publication/source provenance and passively seeds caches
  visible to future tags. The same maintenance workflow fills a missing
  `scriber-backend-runtime-v1` Actions entry from the validated cold transfer
  even when the durable ZIP already existed. For an embedded handoff without
  a new runtime, recover the exact ZIP only on a miss. Always check the
  recomputed fingerprint before saving and never bind an older restore to a
  new fingerprint. Large durable Cargo/venv/wheelhouse snapshots still
  use the explicit `refresh_release_cache_artifacts=true` maintenance path. Tag releases do,
  however, self-heal a missing bounded exact backend, FFmpeg, audio, or
  diarization finished-product artifact after a successful rebuild. Manual
  cache publication is allowed only from `main` with
  `refresh_release_cache_artifacts=true`; feature-branch diagnostics are
  read-only with respect to shared caches. An explicit refresh must enter the
  exact CPython-versioned `.venv` and wheelhouse restore/validation path even
  when the complete backend is already reusable, verify both products, publish
  both durable artifacts, seed missing main Actions caches, and fail unless
  both publishers confirm success. That maintenance path retains exactly one
  Actions-cache generation per allowlisted family, removes superseded internal
  cache-release tags, and current cache publishers keep only their replacement
  asset. Generic durable cache ZIPs must use native Windows bsdtar with standard
  Deflate, archive from inside the source root so dot/hidden files survive, and
  verify exact path/count/uncompressed-length inventory parity before upload;
  keep their current `.zip` names and `Expand-Archive` restore compatibility.
  After best-effort GC, the maintenance workflow must perform a fresh,
  non-best-effort inventory pass that requires the exact computed Rust
  dependency key to be the sole main-branch Rust generation and rejects any
  remaining allowlisted GC candidate. Publish and verify the app release first,
  then upload the four independent finished-component cache products in
  parallel with one private `GITHUB_OUTPUT` file per child. Those
  finished-component uploads remain best-effort and must not delay or
  invalidate an already verified updater release. Heavy
  Actions caches remain restore-only on tags, so a routine release has one
  complete tag-triggered build rather than a duplicate main warm-up plus tag
  build.
- The Rust Actions cache is keyed by normalized Cargo dependency metadata plus
  resolved toolchain/target/profile, not by ordinary app source. The exact
  Tauri bundle-binary set is a separate small cache keyed by full Rust/frontend
  sources, concrete version, commit, toolchain, target/profile, updater runtime
  fingerprint, and the transfer scripts. It must attest and transfer both
  `scriber-desktop.exe` and `minisign-verify.exe`; Tauri enumerates both package
  binaries during `tauri bundle`, even though only the desktop executable is
  launched as the app. A validated hit may run bundle-only packaging; NSIS,
  updater signatures, checksums, and publication evidence are always fresh.
- Before backend sidecar cache save/publication,
  `scripts/ci/select_backend_sidecar_cache_entry.ps1` must validate and retain
  exactly the current internal SHA-256 directory. Never publish the cumulative
  `build/tauri-sidecar-cache` history. Rust/AEC/audio/diarization inputs remain
  outside the frozen Python backend key because those independent products are
  composed after the backend cache is created.
- The release workflow's cache summary distinguishes exact Actions cache hits,
  ambiguous `restore-key-or-miss` Actions outputs, internal `release-artifact`
  fallbacks, and effective `miss` rows. GitHub reports both restore-key hits
  and true misses as `cache-hit=false`, so the workflow also reports short
  fingerprints for normalized files under `build\cache-keys` plus cheap path
  evidence. The same data is uploaded as `release-cache-summary.json` with the
  build artifacts. Combine it with `build-timing.json` sidecar metadata before
  concluding that equivalent input sets rebuilt across tag and main runs; the
  restore report is not by itself proof that PyInstaller or Rust audio sidecar
  work was skipped. The release workflow also uploads
  `release-artifact-summary.json`, which combines those inputs and includes an
  Oracle-ready timing brief plus diagnostic codes for common causes such as
  PyInstaller rebuilds, Rust audio rebuilds, effective cache misses, ambiguous
  Actions restore-key rows, and Tauri bundle dominance. It also captures
  `tauri-windows-bundle.log` plus `tauri-bundle-log-summary.json` so the
  residual Tauri bundle phase can be attributed to Cargo compile/download work
  or NSIS/updater/signing overhead before another cache change is proposed.
  The captured Tauri log is timestamped per line, and the summary reports
  milestone durations around `makensis` and updater signature completion. It
  emits recommendation codes that point to the next investigation path. While
  capturing that log, run `npm run tauri:build` through
  `cmd.exe /d /s /c "... 2>&1"` so Tauri/Node informational stderr is merged
  before PowerShell sees it. The release should fail from the native exit code
  rather than stderr presence.
- GitHub release artifact upload uses `compression-level: 0`; NSIS installers
  and updater metadata are already compressed or small, so recompressing them in
  `actions/upload-artifact` wastes runner CPU.
- Non-tag release workflow runs are cache/warmup evidence by default. They still
  build and validate the installer, but `scriber-windows-release` uploads only
  metadata, logs, timing, checksums, and cache summaries unless
  `SCRIBER_UPLOAD_FULL_NON_TAG_INSTALLER=1` is explicitly set. Signed `v*`
  releases must always upload the installer executable and sibling `.sig`.
- FFmpeg Profile B release builds restore from Actions cache first, then from
  the internal reusable GitHub release artifact `ffmpeg-profile-b-n7.0-v4`, and
  rebuild through MSYS2 only when restored Profile B tools are absent or fail
  validation. Treat every versioned Profile B tag and locked ZIP as immutable:
  reuse an exact existing asset, fail closed on any mismatch, and introduce a
  new `vN` tag plus reviewed lock for changed bytes. General cache refreshes
  must never clobber the locked generation.
- Profile B ffmpeg media tools, about `5.11 MiB` installed. Meeting
  finalization requires the FLAC encoder, Matroska and Ogg muxers, and `amix`;
  keep all four in the profile and fixture gate.
