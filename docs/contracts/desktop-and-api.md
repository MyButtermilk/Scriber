# Desktop and API

## Tauri Runtime

- Tauri is the primary desktop runtime.
- The packaged backend runtime is exact CPython 3.15.3 (`cpython-315`). Release
  defaults are `PythonRuntimeFlavor=Official` and
  `PythonJitMode=Disabled`; they are build parameters, not `.env` or Settings
  values. Before launching the worker, Rust removes inherited `PYTHON_JIT`,
  `PYTHON_GIL`, and `PYTHON_TLBC`, then sets the manifest-bound JIT state
  explicitly. The frozen backend must fail closed when its version, cache tag,
  `python315.dll` hash, runtime-lock hash, flavour, tail status, JIT
  availability, or expected/actual JIT state disagrees with the packaged
  policy. Do not enable general Python environment processing to make JIT work
  in PyInstaller; that would weaken the embedded-runtime isolation contract.
- The Rust supervisor validates `/api/health` before attaching to a backend.
- Managed workers receive `SCRIBER_RUNTIME_MODE=tauri-supervised`,
  `SCRIBER_WEB_HOST`, `SCRIBER_WEB_PORT`, `SCRIBER_SESSION_TOKEN`,
  `SCRIBER_BACKEND_LAUNCH_KIND`, optional private shell IPC env
  `SCRIBER_SHELL_IPC_PIPE`, `SCRIBER_SHELL_IPC_TOKEN`,
  `SCRIBER_SHELL_IPC_API_VERSION`, and writable `SCRIBER_DATA_DIR`. Official
  builds also embed the public `SCRIBER_OUTLOOK_CLIENT_ID` in the Tauri binary
  and pass only a canonical non-nil GUID to the worker; source builds may use a
  valid process environment fallback. Tag releases must fail before expensive
  setup when that repository variable is missing or invalid, and cache
  fingerprints may contain only its presence flag and SHA-256, never the raw
  identifier.
- `/api/health` remains public. Token-protected endpoints must accept the
  session token via `scriberToken` query parameter or `X-Scriber-Token`.
- `POST /api/runtime/frontend-ready` is the proof that the actual WebView reached
  the runtime backend.
- The main WebView reports Long Tasks API support and only bounded monotonic
  timing records over 50 ms through token-protected
  `/api/runtime/frontend-performance`. Keep this event-driven and privacy
  minimal: no polling, entry names, URLs, DOM attribution, route data, or text.
  AutoResearch must compare one source instance and sequence-bounded windows;
  unsupported observers, retained-ring truncation, dropped entries, or a source
  change are `unknown`, never an invented zero. A measured zero additionally
  requires a post-interaction flush request whose source-bound heartbeat was
  observed by the WebView, reported after draining `PerformanceObserver`
  records, and acknowledged after the measurement window ended. Installed
  shell smoke Quit must wait for that bounded acknowledgement barrier.
- AutoResearch B7 hotkey timing starts at the actual Tauri global-shortcut
  callback. The shell emits its Windows-QPC marker only when
  `SCRIBER_TAURI_BENCHMARK_HOTKEY_RUN_ID` contains a non-nil UUID, attaches it
  to the exact Live Mic start/toggle request, and includes only run/sample UUIDs,
  the shell PID, and QPC integers. The managed backend must validate its direct
  parent PID, timestamp freshness, and the configured run before binding the
  marker to that session; Windows key dispatch remains diagnostic-only.
  Installed provider replay must stop at `activation_armed`: the native shell
  binds one exact run/sample/lane and only the actual hotkey callback or the
  primary-button Tauri command may consume it. Replay hotkeys route to the
  strict start endpoint, never through toggle interpretation. Missing QPC,
  lane mismatch, duplicate activation, or an unarmed marker fails closed and
  leaves the activation KPI unknown.
- Rust owns Windows autostart, global hotkey registration, single-instance
  startup, tray/menu shell actions, and worker crash recovery. A persisted
  `desktop-autostart-user-choice` value must be reconciled to the current
  executable path on release startup; `enabled` repairs a missing or stale
  HKCU Run value and `disabled` removes it. Only a missing preference receives
  the install default. The supervisor
  must keep the named single-instance restore event: a second launch exits
  before backend/audio side effects but signals the primary instance to show,
  unminimize, and focus its main window. A mutex-only early return is a UX
  regression for tray-hidden starts.
- The shell starts Python before Tauri builds the first window, so the backend can
  be ready seconds before `setup` runs. Start anything the backend queries through
  shell IPC, such as the native device-event monitor, before Python. Such a thread
  may hold only weak backend access.
- The backend supervisor must also recover a managed process that stays alive but fails `/api/health`:
  allow the bounded unhealthy window (`SCRIBER_BACKEND_UNHEALTHY_TIMEOUT_MS`,
  30 seconds by default), then use the authenticated graceful shutdown path
  before the existing hard-termination fallback and restart it.
- Supervisor retries slow down. Each start that runs out of time doubles the limit
  for the next one (30 seconds, up to 8 minutes), because a killed start loses its
  database work. A backend that exits before it was ready is started again at once,
  then after pauses of 1 to 30 seconds. A failed hotkey registration is retried
  after 0.5 to 30 seconds. Readiness resets the start limit and pause. An explicit
  restart, retry, recording start or update ends the start pause. A new backend
  session or an explicit hotkey refresh ends the hotkey pause.
- Keep Windows shell identity contrast-safe. The installed PE bundle icon
  (`Frontend/src-tauri/icons/icon.ico`), all normal/update/recording tray
  artwork, and the runtime main-window icon use the same white-disc feather at
  taskbar sizes. The canonical feather stays in
  `Frontend/client/public/favicon.svg`; regenerate the high-occupancy SVG
  master, native 16/24/32/48/64/128/256 px ICO frames, 256 px runtime window
  image, and 16/20/24/28/32/36/40/48 px normal tray RGBA variants with
  `scripts\project-python.cmd scripts\generate_windows_app_icon.py`. Tray state
  changes add only a bounded blue update or red recording badge; regenerate
  their DPI-specific raw-RGBA variants and legacy 32 px preview PNGs afterwards with
  `scripts\project-python.cmd scripts\generate_tray_state_icons.py`;
  the Tauri tray must select the native raster nearest the primary monitor's
  scale factor instead of making Explorer downsample one fixed 32 px HICON.
  `build.rs` must watch the ICO so incremental release builds cannot retain an
  older executable resource. Tauri/Tao's runtime `set_icon` currently updates
  only `WM_SETICON/ICON_SMALL`, so the main HWND must also receive explicit
  process-owned `ICON_BIG` and `ICON_SMALL` HICONs created from the native 256
  px and 32 px ICO frames. Keep those HICONs alive for the process lifetime;
  never destroy a handle while Windows may still query it. This does not
  change the in-WebView brand mark: it stays unboxed on light surfaces and uses
  the generated white-disc SVG only in dark mode.
  `Frontend/client/public/favicon-dark.svg` must remain byte-equal to
  `Frontend/src-tauri/icons/windows-app-icon.svg`; both are emitted by the
  Windows icon generator so the boot shell, app header, taskbar, and tray share
  one vector-backed identity.
- Closing the main window normally destroys its WebView2 renderer. The native
  tray and shell stay alive and recreate it on demand. During a File import,
  hide the window so it retains queued files, local preparation and active
  uploads. If still hidden when the queue drains, request close again. Recheck
  for a reopen or another batch before destroying the renderer. Explicit Quit
  and app exit still use the bounded graceful backend and audio cleanup path.
- Only the main WebView may call `file_import_document` and
  `set_file_import_active`. Require the current document and increasing
  revisions. Wait for native admission before sending any files. A rejection
  or three-second timeout blocks the batch. Release after all transfers
  settle, including failures and cancellations. Browser imports skip this IPC.
  Reload or destruction retires the document and marks interrupted work
  unconfirmed. On the next main window, `initialize_desktop_window_frame`
  returns any outstanding notice once. Carry only the `failed`, `unconfirmed`
  and `duplicate` flags. Never persist file handles or replay the import.
- The installed Windows app draws its tray panel in `win32_tray_panel.rs`
  and `win32_tray_panel_render.rs`. Its 344 logical pixel card and the Win32
  layered recording overlay work while the main WebView is closed. Fit the
  panel to the selected monitor's work area at its DPI, preserving the top
  action and footer when an update arrives. Keyboard selection follows the
  action across refreshes. Mouse activation requires the same enabled target
  on press and release. A copy completion and its dismissal timer belong to
  the particular opening and selection. Empty and unavailable transcripts are
  disabled, and a failed recent-history request offers a retry. The native
  update action installs directly from the tray. Keep the panel open to
  show progress and errors. A check alone never requests installation.
  The classic menu and both panels expose Meetings, File, YouTube, Podcasts
  and Settings. Keep the menu IDs, action IDs and destination paths together
  in `TRAY_PAGES`. Opening a workspace does not start recording or submit a
  transcription. During a meeting, its action opens the current session and
  dictation stays unavailable while it owns audio. A Meeting that is only
  finalizing or analyzing works on saved audio, so dictation is available on
  every surface. Starting another Meeting still waits for the open one, and
  installing an update waits for both.
- The separate tray WebView fallback keeps all actions visible without a scroll
  container. Create it asynchronously and serialize competing show requests.
  Rows share available height and supplementary descriptions collapse first.
  Use `scripts\project-python.cmd scripts\smoke_frontend_browser.py --layout de-dark --auxiliary-windows`
  for idle, meeting, update, error and recent views at 386 × 668, 560 and 480 logical
  pixels. This check simulates Tauri events in Chrome. It covers the fallback
  only. Arrow keys, Home and End skip disabled targets. Entering history and
  returning restore focus. Invalidate delayed hides on navigation or reopening
  and serialize live toggles while a command or its dismissal is pending.
  The WebView refreshes recent transcripts on every native show
  through `scriber-tray-opened`, and after installing its listener on first
  startup. Abort and generation guards prevent older requests from replacing
  newer history. The Transcript routes' `/recent` and `/{id}/copy` reads use
  one durable SQLite snapshot each: completed rows only for the list, current
  canonical head content when available, and durable Mic/legacy content when
  no artifact head exists. Never copy cached previews or in-memory history.
  Labels are bounded plain-text previews; empty text stays visibly disabled.
  Copy validates the selected ID and final status again, runs off the UI
  dispatcher, and uses an owned Scriber HWND for Windows clipboard ownership.
  Entering Recent Transcripts may reuse an in-flight read from that opening;
  a new native opening must still invalidate it. Refresh shortcut labels on
  opening, never on recording/update status events. Subscribe before reading
  initial tray status, bound listener setup, and reject late snapshots after
  newer events. Native unchanged status skips icon/menu/event work; app-wide
  status delivery already reaches the tray and must not be duplicated.
  A failed or stalled opened-listener registration must still perform the
  initial shortcut/history read. Dispose timers and late listeners on unmount.
- Validate the entire submitted shortcut set before changing Settings or
  releasing a working registration. Keep Windows modifier aliases equivalent
  across capture, save, readback and native registration. A numeric keypad
  navigation event follows its logical key. Reject unsupported and ambiguous
  keys, including `NumpadEqual` while the Windows plugin maps it to E.
- Rust registers both live-mic shortcuts and the Meeting shortcut after the
  token-protected backend identity is ready. Fresh installs default to
  `Ctrl+Shift+D` for Live Mic, `Ctrl+Shift+F` for post-processing, and
  `Ctrl+Shift+M` for Meetings; persisted `.env`/Settings choices remain
  authoritative. Startup, authentication, Settings-read, and primary-shortcut
  failures remain retryable. An unavailable optional shortcut is a stable
  degraded state: keep every successfully registered shortcut active and wait
  for an explicit Settings refresh instead of tearing them all down on every
  supervisor tick. Registration, shortcut capture, and resume must share one
  serialized shell mutation lane. The normal hotkey
  must keep plain live dictation output. The post-processing hotkey must
  dispatch only to the dedicated live-mic post-processing endpoint and must
  not affect File or YouTube jobs. The Meeting hotkey must reveal, unminimize,
  focus, and navigate the existing main WebView to `/meetings` before its
  backend detection event is dispatched. Queue navigation by monotonic id until
  the WebView listener acknowledges it so an early startup hotkey cannot lose
  the route change.
- Only the visible main window can obtain a `hotkey_capture_renderer` ID.
  Send it as `owner.renderer` with an increasing `owner.capture` for each
  dialog calling `set_global_hotkey_capture_active`.
  Hide, reload and destruction retire that renderer ID. On hide, send
  `scriber-hotkey-capture-cancelled` with the retired ID. Release shortcuts
  off the UI thread. A late release or cancellation must leave a newer
  dialog alone. Keep each draft separate from the confirmed shortcut.
  Use the keyboard layout for letters and physical codes for the number
  row and keypad. Block unsupported keys before saving.
- Dictation, post-processing and Meetings need distinct shortcuts. The
  settings route checks a changed set as a whole before it writes, so swaps
  work and older profiles with a conflict stay editable elsewhere.
- For a lost single-shortcut PUT reply, serialize one uncached
  `GET /api/settings` with the writes and bound it to ten seconds. Require
  the requested binding to match the display value and any raw value in
  the same backend session. Preserve unrelated drafts. An explicit rejection
  or mismatch keeps the prior binding. Never repeat the PUT. Refresh native
  shortcuts after confirmation even if the original dialog has closed.
- The shell's loopback JSON client pools only bodyless GETs. A pooled GET
  may retry once on a fresh socket if the old connection goes stale before
  any response bytes arrive. Send each POST once on a fresh connection.
  Losing the response to `/api/live-mic/toggle` or
  `/api/live-mic/toggle-post-processing` can mean a stop already succeeded.
  Replaying it could start another recording.
- Python push-to-talk polling is replaceable lifecycle plumbing, not the owner
  of provider finalization. On key release it must schedule the controller's
  tracked background stop and shield that task from poller cancellation so
  hotkey re-registration or shutdown cannot strand `_is_stopping` or lose the
  transcript. Shutdown must continue to drain that tracked stop task.
- Native push-to-talk press/release requests carry one opaque gesture UUID and
  increasing revision assigned at the shortcut callback. The backend rejects
  superseded edges before awaiting audio admission and rechecks ownership after
  the wait. A newer release cancels delayed or queued PTT starts; an old release
  must not stop a successor or a UI-owned recording. Preserve admitted gesture
  metadata through continuation and benchmark activation.
- The frontend owns automatic checks, cached about weekly by default, and
  suppresses prompts during recording and transcription. The native tray
  checks on demand using the same Tauri plugin. Keep the native install
  action outside generic WebView tray IPC. The main and fallback tray WebViews
  share `desktop-updates.ts`. All three entry points use a single owner in
  `TrayState`. WebViews can check for updates and close metadata resources.
  Rust owns each download, signature check and installer launch. A WebView
  must answer a one-use challenge from its own activity feed before download
  and again after the final readiness check. Reload or destruction cancels
  its pending download. An installer already launching stays under Rust
  ownership even if the WebView disappears. Keep the tray and windows intact
  until the plugin exits. A launch failure can resume only its own backend
  shutdown. An explicit quit always wins. Both checked-in and generated
  updater configs use quiet installation.
  The authenticated, uncached `GET /api/runtime/update-readiness` returns
  `apiVersion`, `idle` and an opaque `revision` (null when busy). Compare
  two confirmed idle snapshots around the verified download. A backend
  restart, even a short audio claim, missing confirmation or ongoing work
  prevents handoff. Check the shell's File import generation too. A transfer
  can start and finish before a durable job appears. Allow imports during
  download and reserve the unchanged idle generation through installer launch.
  Count a pending HTTP upload from before the first multipart read through
  durable handoff or cancellation cleanup, even after a client timeout.
  An uncertain queue commit remains busy until reconciliation resolves its
  exact job identity, even when no worker is running.
  Count a native shortcut press before accepting its gesture and through
  HTTP completion. A pending press prevents the final reservation. Once
  reserved, reject new presses before assigning a gesture or showing a
  preview. Always deliver an existing push-to-talk release. Failure must
  leave the next press free to start a new gesture.
  After joining standby, the shell sends one conditional
  `POST /api/runtime/update-reservation` to the verified managed listener.
  Require loopback, the session header, no browser Origin, `apiVersion` and
  the exact idle `revision`. Any overlapping mutation, direct microphone
  start, queue recovery or podcast admission wins, including work that ends
  during the final storage read. Close new admissions and signal shutdown
  together on the server loop. Reads and explicit Quit remain available.
  Require a matching acknowledgement and confirmed managed process exit
  before calling the updater. An older backend, lost reply or timeout must
  veto launch and leave supervision able to recover. Never retry this POST.
  Keep the reservations through verification, extraction and launch. The
  plugin's pre-exit hook cannot veto an installer launch.
  No transcript or meeting content belongs in either update route.
  Do not add a Python update poll. Re-reading unchanged backend access on
  focus or a health check must leave the socket and its activity guard alone.
  A real access change still requires a new live snapshot. Report download
  completion only after signature verification. Failures release the gate.
  Keep the installing phase process-local: Windows exits before the installer
  finishes, so localStorage must retain only the stable available/current
  result. Migrate old persisted installing entries against the running build
  version and clear their last-check timestamp so startup can check again.
  Reading that cache must never claim a new native installation is active.
  Production update builds must use signed Tauri updater artifacts, a public
  HTTPS `latest.json`, and publication verification. `scripts/build_windows.ps1`
  may accept a local `TAURI_SIGNING_PRIVATE_KEY_PATH`, but it must normalize it
  to `TAURI_SIGNING_PRIVATE_KEY` before invoking Tauri; do not commit updater
  private keys. If `latest.json` lists a signed updater artifact, the matching
  sibling `.sig` file is required in collected release assets; do not silently
  upload a signed metadata file without the corresponding signature asset.
- Official GitHub publication must remain draft-first and ID-bound. Discover
  an existing draft through bounded authenticated release-list pagination,
  bind the exact numeric release ID before upload, and refuse any published
  match. Before binding either a new or existing draft, call GitHub's bounded
  `releases/generate-notes` endpoint for the exact release tag and event SHA and
  require HTTP 200. The bound release must retain the exact
  `Scriber X.Y.Z` title, event-SHA `target_commitish`, and freshly generated
  body; never patch or adopt foreign/edited metadata. Evidence may retain only
  the title, target SHA, bounded UTF-8 body length, and body SHA-256, never the
  body itself. Create a missing release as an empty draft with
  `generate_release_notes=true`; never attach assets in a tag-based create
  command. Delete and upload assets only through numeric
  release/asset IDs or that exact release's validated `upload_url`, with a
  final ID/tag/draft read immediately before every mutation. The last asset
  identity/download and release-metadata verification plus numeric-ID publish
  PATCH belong to one transaction helper. Recheck the expected-state metadata
  immediately before and after that PATCH. Verify the same release ID, tag,
  title, target, body identity, and every asset ID, name, byte size, GitHub
  SHA-256, and bounded download hash immediately after publication. On any
  postcondition failure, restore that exact release ID to a verified draft; if
  rollback cannot be verified, delete only that ID and require an HTTP 404.
- Ordinary [Live Mic dictation](microphone.md) uses Python-owned `auto` or
  guarded `paste`. A global sequence of typed characters and the legacy
  `injectText` IPC cannot enforce the per-session window identity. Explicit
  `type`, `sendinput` and `tauri` selections therefore require manual insertion
  from history for these sessions. Never silently substitute clipboard paste.
  Standalone and explicit benchmark paths retain their existing strict methods.
  In the standalone Python and Tauri paste paths an explicit
  `SCRIBER_PASTE_PRE_DELAY_MS=0` disables the Word/Outlook pre-delay.
  The default remains 80 ms.
  `office_text_insert.py` first binds the exact focused classic Office `_WwG`
  editor by HWND and inserts via NativeOM without touching the clipboard.
  At recording start the ordered worker may prepare Python and DLL bindings
  for the focused Office target. This preparation must never obtain a
  document, selection or COM object. Reacquire those at delivery, including
  for polished text. A preparation failure must leave lazy loading available.
  Preserve the UTF-16 BSTR length, repeated target checks, bounded COM
  cancellation, conservative unsupported-selection fallback, and terminal
  outcome after an uncertain write; never retry that write through paste.
  Modern Word comments share the document's `_WwG`. A read of
  `Selection.LanguageID` can report Word error 4605 even when
  `Selection.Comments.Count` is zero. Before any `TypeText`, resolve that
  case only to a focused, writable comment editor in the same process under
  that HWND. Use UI Automation to fill an empty draft and position the
  caret at its end. For existing drafts, deliver printable UTF-16 units at
  the selection with a focus check before each unit. Only confirmed progress
  renews the COM watchdog. Never replace a populated draft, submit the
  comment, or retry a lost card in the document or via the clipboard.
  By default in a Chromium browser or Electron host, `auto` uses
  `runtime/windows_editor.py` to send printable UTF-16 units directly to the
  original `Chrome_WidgetWin_1`. Chromium can open the clipboard without a
  reader HWND on a worker thread. Keep anonymous reads blocked by default. Revalidate
  the target, revocation and focused native control before each block of up to
  32 `WM_CHAR` units. Send the block with `SendNotifyMessageW` and its last unit
  with a bounded `SendMessageTimeoutW`. Windows handles sent messages in order,
  so that reply confirms the whole block. `PostMessageW` followed by `WM_NULL`
  does not. Send no Enter or Tab commands. Represent line breaks with
  U+2028 and tabs with spaces in the editor only. A timeout or partial write
  ends automatic delivery for this dictation. Never also send Ctrl+V. A
  message acknowledgement alone does not establish what a web page displayed.
  This identifies a native window and focus control, not a particular DOM
  field or tab. An explicit `paste` choice keeps its guarded clipboard path.
  `windows_clipboard_lease.py` restores verified standard Edit consumers after
  their confirmed read completes. Other controls, including RichEdit, may
  reread formats and keep the conservative delay. For bound dictation, always
  delay rendering, even with early restoration disabled. Verify the foreground
  before publication, immediately before dispatch and again when the reader
  requests text. By default reject unknown or foreign readers. Always reject
  other visible windows and owner-destruction renders. A dispatched Ctrl+V
  alone is no receipt.
  With the explicit per-user `SCRIBER_FAST_CLIPBOARD_PASTE=1` setting,
  `auto` keeps native Office insertion first. For an ordinary writable Win32
  `Edit` in the accepted process it sends a single bounded `WM_PASTE` to the
  focused control. The message carries no text. Other controls and explicit
  `paste` use one Ctrl+V per block. Both paths require the delayed clipboard
  read. A timeout or missing receipt is terminal. Both `auto` and `paste`
  allow anonymous, embedded child and hidden helper reads for up to 1.5 s after dispatch
  only with the original native focus, process generation and window intact.
  A successful delayed render reports a handoff, not proof of editor content.
  Restore verified single-read Edit controls on release. Other readers get
  300 ms from the first render for further reads. Chromium compares the
  clipboard sequence of the paste event with each `getData` call and returns
  an empty string after an early restore. A web editor with its own paste
  handler then inserts nothing although the handoff succeeded.
  This runs on the clipboard owner thread, outside the delivery wait. A
  following paste waits for it.
  Recheck the sequence under lock. Refuse to replace an incomplete snapshot,
  including a bitmap without a saved DIB or DIBV5. An application-registered
  format that its owner cannot supply is empty for every reader and may be
  skipped. Before publication, retry a busy clipboard briefly and save a newer
  copy again. If the clipboard stays unusable and nothing was dispatched,
  `auto` may deliver directly to a verified Chromium host. Do not retry
  unconfirmed writes with keystrokes or another paste.
  Wait up to 500 ms for keys still held from the stop hotkey, then lift Shift,
  Alt or Win under Ctrl within the same input batch. Classic console windows
  report their client's thread, so read focus from the foreground queue and
  join line breaks, which would otherwise run as commands.
  Clipboard-based injection paths, including the default Python
  paste path and Tauri `injectText`, must preserve a bounded snapshot of safe
  HGLOBAL-backed clipboard formats before setting transcript text. This includes
  application-registered formats in the Windows `0xC000..=0xFFFF` range (for
  example HTML/RTF and Chromium metadata), while handle formats such as
  `CF_BITMAP` or `CF_ENHMETAFILE` must never reach `GlobalSize`/`GlobalLock`.
  Restore the snapshot only if the clipboard sequence is unchanged; do not
  regress this to text-only clipboard preservation.
  Live Mic insertion (the pipeline `TextInjector` and deferred or
  post-processed output via `inject_text_once_async`) runs on one dedicated,
  ordered `scriber-text-injection` worker, never on the asyncio loop: lease
  waits, pre-delays, Office COM, and typing fallbacks otherwise stall
  WebSocket delivery and a successor recording. Cancellation withdraws an
  insertion still queued behind another (focus may have moved) and waits for a
  started dispatch. During dictation, show realtime finals in Live Mic and
  retain them until the stop pins a destination. Queue the ready text at
  the start of pipeline stop, before waiting for provider finalization.
  `TextInjector` owns that queue so a Soniox CancelFrame cannot withdraw
  the text. End/Stop/Cancel frames, flush and cleanup drain it. Finals arriving
  while an insertion runs (for example behind the previous paste's clipboard
  lease) are coalesced into one insertion instead of one lease wait each.
  Emergency stops retain that session's insertion predecessor until its
  remaining output settles, even after native capture is released. A later
  recording may capture immediately but must not insert ahead of older text;
  shutdown must retain and join the owning finalizer.
  If that deferred recording fails, insert its retained raw speech after the
  predecessor, respecting disabled text injection and skipping LLM polishing.
  The synchronous `flush()` remains only for the benchmark visible-text
  contract. In standalone injectors that permit a typing fallback, an interrupted
  `keyboard.write` is terminal, never retyped through pyautogui, and injector
  failures log exception types only. Log FFmpeg upload-encoding failures by
  exit code and error type only; its stderr names temporary paths under the
  user profile.
- Shell IPC diagnostics may expose the latest `injectText` attempt only in
  sanitized form: error codes, fallback reason, allowed markers, restore status,
  `preDelayMode`, requested/applied pre-delay numbers, timing numbers, and
  hashed foreground identifiers. Never store transcript text, raw pipe names,
  session tokens, raw HWNDs, raw window titles, or raw process identifiers in
  diagnostics or support bundles.
- Readiness can produce the safe Tauri injection smoke with
  `-RunTauriTextInjectionSmoke` only when Shell IPC env vars are present. The
  full target-app matrix still needs real scenario reports; the runner may
  aggregate them with `-RunTauriTextInjectionMatrixBuilder`, but must not
  replace the manual Notepad/Office/browser/Electron/elevated/clipboard
  coverage with validate-only evidence.
- The same private shell IPC exposes native diagnostics such as `audioProbe`.
  These diagnostics are not public API and must not expose raw endpoint IDs.
- Native Windows device-event diagnostics are surfaced through
  `microphone.nativeDeviceEvents` in `/api/runtime/audio-diagnostics`, backed by
  private shell IPC command `nativeDeviceEventsStatus`. Keep this status
  redacted: event counters, mode, COM/registration state, post results, hashes,
  and age/timing values are allowed; raw IMMDevice endpoint IDs are not.
- Private shell IPC is a bounded multi-instance transport. Python uses
  OVERLAPPED named-pipe I/O with `CancelIoEx` followed by completion draining;
  never free an OVERLAPPED request or its buffers while cancellation is still
  pending. Rust workers must contain command panics and close every pipe through
  their ownership guard even on unwind. Narrow Python domain locks preserve
  ordering for audio, overlay,
  injection, and Outlook mutations without serializing unrelated commands.
  Rust owner-level mutation lanes remain authoritative for audio lifecycle and
  overlay state, including calls that bypass IPC such as the global hotkey.
  `overlayAudioLevel` is the exception: it stores one atomic value that only a
  visible recording pill reads, so it takes neither overlay lane. Do not restore
  a single process-wide transport lock or a single-instance server.
- Six Rust workers each own one overlapped pipe instance and accept their own
  clients. Several instances therefore stay open between short requests. With a
  single accepting thread the pipe name could vanish for a moment, and a client
  failed with "file not found". Reads, acknowledgement waits and accepts end on data, a deadline or
  the shared shutdown event. Do not bring back `PeekNamedPipe` polling, and
  drain a cancelled operation before its buffer or `OVERLAPPED` is dropped.
- Shell IPC response delivery must remain bounded. Do not add an unbounded
  `FlushFileBuffers`. Every complete response uses a request-ID- and
  API-version-bound `responseAck` before the pipe instance is reclaimed; a
  client disconnect is not an acknowledgement. If delivery of a successful
  capture, prewarm, or Meeting audio start cannot be confirmed, Rust must roll
  that start back. Missing acknowledgement for non-start commands remains a
  delivery diagnostic and must never acquire audio rollback semantics.
- Private shell IPC routes `audioCaptureStart`, `audioCaptureStop`,
  `audioPrewarmStart`, and `audioPrewarmStop` through an allowlisted
  `scriber-audio-sidecar --stdio` handshake. Normal WASAPI capture/prewarm is
  enabled by default; `SCRIBER_RUST_AUDIO_DISABLE_WASAPI_CAPTURE=1` exists for
  tests that need to force the unavailable path. Python must fail visibly if
  the sidecar cannot deliver frames; do not add a Python capture fallback.
- `scriber-audio-sidecar` is a separate Cargo binary for crash-isolated audio
  work and is the standard live-mic capture path.
- Backend restart and Tauri exit must call the audio sidecar cleanup path before
  backend process changes or shell exit.
- Managed backend restart and Tauri exit must request the token-protected
  `/api/runtime/shutdown` path and allow the backend's bounded cleanup window
  before escalating to process termination. Do not regress this to an
  immediate kill that can lose debounced settings or pending transcript writes.
  The aiohttp app closes active WebSocket clients (`WSCloseCode.GOING_AWAY`) on
  shutdown and bounds `AppRunner(shutdown_timeout=2.0)` so an open WebView
  socket does not stall `runner.cleanup()` until Tauri kills the backend before
  SQLite stores close.
- Python owns recording state and provider work.
- Local `npm run tauri:dev` must build the current `scriber-audio-sidecar`
  before Vite starts. The Cargo package keeps
  `default-run = "scriber-desktop"`. This prevents a stale debug sidecar or
  Cargo's multiple-binary ambiguity from making the Meeting route test disagree
  with installed capture behavior.

### Background dictation insertion notice

The optional private shell command `dictationInsertionSkippedNotify` accepts
only `reason` with the exact value `target_changed`, `target_unavailable`,
`clipboard_changed`, `insertion_unconfirmed` or `method_unsupported`. Reject
extra payload fields.
Queue it off the insertion path without transcript, target or session data.
The foreground main window owns the in-app notice. Otherwise Windows can show
a short localized reminder to copy the dictation from History. For uncertain
insertion, check the target first to avoid duplicates. For an unsupported
method, offer manual paste. A changed clipboard before dispatch means the
user can copy the full text, unless a previous part was already inserted.
Delivery never changes the clipboard or overlay.

## REST and WebSocket Contracts

- WebSocket events are versioned with `apiVersion`. The app and recording
  overlay each own their connection. Ignore stale callbacks after a token
  change. Only the app reports frontend readiness.
- `useSharedWebSocket` delivers lifecycle events by default. Consumers opt
  into `audio_level`, `meeting_audio_level` or `transcript_progress`. The
  low-level `subscribe` API receives all three by default. The main app
  subscribes to transcript progress. Refresh cached histories and details
  after reconnect so missed changes do not leave a stale transcript.
  A client can send `meeting_levels:meter`, `meeting_levels:presence` or
  `meeting_levels:off` on its authenticated socket. The first is for visible
  meters, the second is for the small activity indicator. Hidden views opt
  out. Preserve the old cadence until a client requests a mode. This controls
  only visual feedback. Keep recording, live speech and lifecycle events
  independent of the meter subscription.
- On Live Mic entry, read `GET /api/state` even if the shared socket is
  already connected. Buffer incoming words by session during the read and
  its one retry on failure. Cancel on unmount. Poll only while an active
  session has lost its socket.
- Snapshot `current.content` and `current.finalSequence` together. The
  sequence starts at zero per recording and advances only when a final
  phrase is appended. Its `transcript` event carries the same positive
  `finalSequence`. Merge the snapshot and buffered finals by session and
  sequence, never by matching words. Preserve newer interim text and
  warnings. A late read can fill a known gap without reopening a stopped
  session or replacing its successor. Accept older unsequenced events.
- Use builders and validators in `src/core/ws_contracts.py` when adding events.
- `GET /api/settings` reads the current runtime configuration under the same
  lock as `PUT /api/settings`. A GET can reconcile an unconfirmed change once
  the update has entered the controller. It cannot confirm delivery of a PUT
  still in transit. Successful responses share the same uncached snapshot,
  including `postProcessingEngine`, `localPolishingVariant` and unmasked
  `apiKeys`. Keep these values out of logs. Persistence is debounced, so the
  response confirms runtime state without guaranteeing a completed disk write.
- The speech provider and live cleanup have independent confirmation states
  shared across navigation. Only the newest provider selection owns its label.
  Hide stale local claims in Settings and Live Mic while a change is pending.
  Reconcile an unknown PUT outcome with a fresh GET without repeating the PUT.
  If a cloud switch could still be in transit and the GET reports local, keep
  the warning and offer a separate check before dictation.
- `GET /api/onnx/models` separates installed files from the selected model
  and active speech provider. Use `POST /api/onnx/download` with
  `{"modelId":"cohere-transcribe-2","quantization":"q4"}` for the optional
  export. Treat the verification phase as pending. The UI applies model and
  format together, waits for installation and confirms `defaultSttService`
  separately before claiming that recognition runs locally. Deleting a model
  in use returns HTTP 409. No client should retry a removal in the background.
- File and YouTube starts opt into a duplicate check with `?duplicates=check`.
  HTTP 409 with a validated `duplicate` object identifies a prior or running
  transcript. Offer to open it. Only an explicit restart uses
  `?duplicates=allow`. HTTP 503 with `duplicate_check_unavailable` means the
  check failed before a job was created. HTTP 400 with `onnx_model_missing`
  links to `/settings#setting-onnx`. A timeout or unusable success response
  still requires reconciliation. Never infer from it that no job was started.
- File and YouTube submissions return `admissionPending` set to true when
  the backend owns the request but cannot yet confirm the queue commit.
  Even a 2xx reply with a valid transcript ID remains unconfirmed unless
  the flag is absent or false. Check history before offering another start.
  Never resubmit automatically. The flag belongs only to the initial reply.
- `POST /api/youtube/channel` resolves a public `source` (handle, channel ID
  or supported HTTPS channel link) using the configured YouTube Data API key.
  The result contains `channelId`, `title`, `url` and up to 25 public videos in
  `items`. Keep errors to a stable `code` and a user-safe `message`. The app
  stores subscriptions and seen markers locally. It does not subscribe the
  user's YouTube account. Only explicit actions fetch updates, advance read
  markers or submit a video. Batch refresh allows three concurrent channels.
- `POST /api/youtube/channel/search` finds channels by name. The body is exactly
  `{"query": "..."}` with 1 to 100 characters. `items` holds up to ten
  channels with `channelId`, `title`, `handle`, `description`, `thumbnailUrl`,
  `subscriberCount` (`null` when the owner hides it) and `videoCount`. Errors
  use the codes of the channel lookup. A search costs 100 of YouTube's 10,000
  free daily quota units. Send it only when the user submits the field, never
  while they type. The client may repeat a handle that does not exist as one
  name search.
- `POST /api/podcasts/subscriptions` accepts `feedUrl` and an optional boolean
  `autoProcess`. Directory and RSS entry default to manual in the UI and send
  the chosen value explicitly. Omitting it still means `true` for older clients.
  When enabled at creation, only the newest supported episode can queue, and
  only with an unambiguous publisher GUID. There is no older substitute.
  To apply rules before any paid work, subscribe manually, preview and save
  the rules, then enable automatic processing for future discoveries.
- `GET /api/podcasts/episodes` searches the local library. Optional `subscription`
  scopes it to one current subscription. Without an ID, supply a nonempty `q`
  or a `filter` other than `all`. Match trimmed `q` (up to 500 characters) as a
  literal substring of podcast or episode titles after NFC normalization and
  Unicode case folding. `filter=transcript` accepts completed File transcripts
  even after summary failure. Exclude pending deletions without loading text.
  `filter=unread` selects completed episodes neither read nor played.
  Return uncached `{items, total}` with each item's `subscriptionId`, up to 50
  items at `offset` (0–100000), ordered by publication, discovery and ID descending.
  `GET /api/podcasts/subscriptions/{id}/episodes` also accepts `q` and `filter`
  and preserves its existing `view=unread` contract. Reject conflicting `view`
  and `filter` values. Searches never mark episodes seen or read, schedule work
  or call the external directory.
- Both episode lists and the episode in `GET /api/podcasts/transcripts/{id}`
  include `mediaVersion` for local playback positions. Use the first 16 lowercase
  hex characters of SHA-256 over the UTF-8 enclosure URL including the query,
  excluding the fragment. Treat it as an opaque change detector. A rotated
  signature can invalidate a position even for unchanged audio. Never return
  the media URL itself. A missing transcript link still returns `{episode: null}`.
  Keep resume positions in local webview storage. Only actual playback sets
  `playedAt` automatically. Opening a page or a resume choice starts no stream.
- `GET /api/podcasts` includes each subscription's local `rules`. An unrestricted
  subscription has `{"include":[],"exclude":[],"maxDurationMinutes":null}`.
  Migration keeps each `autoProcess` setting and adds unrestricted rules. An
  unreadable stored rule set is returned as `null` and prevents new automatic
  jobs until the user saves valid rules. The library response is uncached.
- `POST /api/podcasts/subscriptions/{id}/rules/preview` accepts only `{rules}`
  with all three fields. Use a request body to keep title terms out of URLs.
  Return an uncached `{items}` for up to the 20 newest locally known episodes
  in library order. Each item contains `id`, `title`, `durationSeconds` and
  `reason` (`match`, `excluded`, `no_match`, `unknown_title`, `too_long`,
  `unknown_duration`, `uncertain_identity`). Apply the same title, duration and
  identity checks as discovery. A match does not imply a new or queued episode.
  Preview never starts the scheduler, migrates data, refreshes feeds, reads
  transcripts, downloads audio or marks progress. The editor requires a
  successful preview of the current draft to save rules.
- `PATCH /api/podcasts/subscriptions/{id}` accepts either `{rules}` as above
  or the existing `{autoProcess: boolean}`. Both return `{ok:true}`. Unknown
  subscriptions return 404. Reject malformed or mixed updates with 400.
  Both title lists accept up to 12 trimmed, nonempty terms of at most 64
  characters each. Use literal substrings with NFC and Unicode case folding.
  Any exclusion wins. An empty inclusion list accepts all remaining titles,
  otherwise require at least one inclusion. Title rules require a complete
  episode title. The optional limit is an integer from 1 to 1440 minutes or
  `null`. With a limit, unknown, invalid or longer durations require a manual
  start. Feed metadata cannot cap provider charges.
  Rules only restrict automatic queuing of newly discovered eligible episodes
  during refresh when `autoProcess` is on. Editing rules never toggles that
  switch, revisits existing jobs, or changes manual queue and retry semantics.
  Enabling it never backfills. Disabling it releases queued episodes without
  a transcript ID and leaves active work alone.
  Keep rule terms and preview rows out of logs, events and provider requests.
- `GET /api/transcripts/{id}?view=recovery` checks saved progress on demand.
  The response contains only `id`, `type`, `status` and the boolean
  `resumeAvailable`. Read the live record or just its type and status in SQLite.
  Only failed or stopped File and YouTube transcripts need the latest job's
  checkpoint and retained source check. Keep these responses uncached. Missing
  or deleting transcripts return 404 and unavailable storage returns 503.
  This read never queues work. An explicit `POST /api/transcripts/{id}/resume-file`
  rechecks ownership, source hash, frozen route and pending provider requests.
  The default detail response remains unchanged.
- Active File and YouTube history, search and detail responses may include
  `progress`. Each sample fully replaces the previous one. It contains `phase`
  (`captions`, `download`, `preparing`, `uploading`, `transcribing`, `finalizing`,
  `speakers`, `retrying` or `summary`) and UTC ISO timestamps `phaseStartedAt`
  and `sampledAt`. Optional `unit` and `completed` describe downloaded `bytes`
  or completed `parts`. Include `total` only when known. `etaSeconds` covers
  the current phase only, including the delay until a scheduled retry.
  `estimatedRemainingSeconds` covers time to the transcript during transcription.
  Subtract the time since `sampledAt` once. Expiration never means success.
  [Provider measurements](providers-and-media.md#provider-requests-and-media-processing)
  explain when each estimate is available.
- The versioned `transcript_progress` event carries `transcriptId`,
  `transcriptType` and that same snapshot. Coalesce pending sends per transcript.
  Update only the running item without invalidating queries per sample. Keep
  `history_updated` for lifecycle changes and active summary ownership. Ignore
  superseded samples and clear them on cancellation, deletion or a terminal
  status. A pending summary only shows progress with a live worker.
  A scheduled retry reports `processing` and reason `retry_scheduled`.
  Preserve its countdown even on an earlier backend reporting `job_done`
  for a single attempt. Retrieving the provider output remains part of
  transcription until the result is available.
- The versioned `summary_preview` event carries `transcriptId` and the sanitized
  `html` of a summary that is still being written, at most every 0.4 s and only
  while its summary runs. Each event replaces the previous one, and an empty
  `html` takes a rejected attempt back before the next request. Never store,
  copy or export it. `history_updated` announces the stored summary.
- `/api/health`, `/api/runtime`, and frontend-ready payloads are versioned and
  validated through `src/core/rest_contracts.py`.
- Add or update contract tests when changing payload shape.
- Frontend REST consumers should use `Frontend/client/src/lib/api-types.ts`
  instead of ad hoc `any` boundaries.
- `/api/runtime/logs` may expose only a compact human-readable message plus
  bounded, allowlisted structured context. Recursively redact public metadata,
  omit arbitrary identifiers, secrets, transcript/prompt content, and extras,
  and keep the complete machine record in the local log file. The Debug Console
  keeps technical context and long legacy messages collapsed by default, shows
  named hot-path startup/finalization timings, and offers per-entry copyable
  redacted JSON rather than rendering dictionary dumps inline.
  Keep the compact timing summary for microphone, audio, transcript and paste
  completion. Use the same entry's activation timing when the hotkey timing
  is absent, including button starts. Format individual encoding, HTTP and
  post-processing spans only when technical details are expanded.
  File/Podcast correlation and explicit job/transcript/episode/subscription
  cross-references are permitted only as validated opaque UUIDs. Keep upload
  references distinct from durable job references and preserve the hand-off.
- Every STT execution must log one credential-free runtime configuration with
  workload, provider, exact effective model, mode, language, sample rate, and
  channel count; Soniox also includes the selected region. Never include API
  keys, authenticated URLs, request payloads, or transcript text. Keep full
  pairwise hot-path matrices in the latency metrics store rather than normal
  human-facing log messages.
- Live-dictation latency traces use the canonical activation-to-visible-text
  vocabulary in `src/core/hot_path_tracer.py`. Preserve distinct hotkey and
  button activation markers, the primary
  `activation_received_to_final_text_observed_ms` KPI, the secondary
  `stop_requested_to_final_text_observed_ms` KPI, and non-speech overhead only
  when an authoritative fixture duration is supplied. `final_text_observed`
  is an external target-observer event bound by run/sample/session and QPC
  identity; an injector callback or paste return is not proof that text became
  visible. Missing markers remain missing/unknown and must never be synthesized
  as zero.
- Installed provider replay runs Microsoft, Soniox, and Speechmatics separately
  at exactly 5, 15, 30, and 60 seconds. Speechmatics traverses the real
  `speechmatics_async` Batch-v2 adapter/parser through a one-shot local raw
  transport that fully validates the uploaded WAV and never performs network
  I/O. Microsoft's one-shot transport likewise keeps the real Azure-MAI
  adapter/parser but requires the frozen North Europe URL, API version, model,
  locale, request definition, and `local-replay` credential sentinel. Before
  activation it builds bounded references with the bundled ffmpeg; after stop
  it decodes the actual uploaded MP3 and binds it exactly to the hash-verified
  48-kHz PCM fixture plus at most two seconds of zero tail. Candidate evidence
  must attest the preparation actually used, not only the requested switch:
  capture-time fallbacks or failed media validation invalidate that replay sample.
  Promotion evaluates both canonical KPIs for every
  provider-duration series; it must fail closed when a series is missing,
  invalid, failed, or slower than its matching baseline. Do not pool durations
  or score the legacy provider-final tail. Non-speech overhead is numeric only
  when fixture bytes, format, duration, and measurement phase are attested. Keep Azure capture-time
  MP3 and Speechmatics Rust WAV default-off unless newer matched evidence passes
  the same no-regression contract.
- Soniox Realtime transcript insertion uses only finalized transcript frames.
  Soniox owns semantic endpoint detection; local VAD may support diagnostics
  but must not force provider turn endpoints or transcript commits. A Live Mic
  hotkey stop must send Soniox manual finalization before ending the websocket
  stream and must wait for the answer to that request (`<fin>` or `finished`),
  with or without text. A final from an earlier endpoint that was still in flight
  does not end the wait. Finals already pushed must reach the transcript before
  the pipeline is cancelled. If a connection ends inside a sentence, its
  confirmed words are kept before the reconnect.
- Interactive Live Mic stop controls use the token-protected
  `POST /api/live-mic/stop-request` acknowledgement path. It must return a
  bounded `202` without awaiting provider finalization, remain idempotent for
  repeated stops, and never arm a deferred toggle. The existing state and
  WebSocket events remain completion authority; `/api/live-mic/stop` is kept
  only for compatibility callers that explicitly need a synchronous result.
  Routes that upload the whole recording after stop get a finalization budget
  of 8 s plus 0.35 times the recording length, capped at 600 s (below the
  900-second provider requests); the ElevenLabs/OpenAI realtime streams keep
  their 90-second ceiling. A 90-second ceiling for whole-recording uploads
  cancelled long dictations and discarded them. Stop-path failure logs carry
  exception types only.
- A Stop click in a recording overlay carrying a session owner sends that UUID
  as `expectedSessionId` (lowercase hexadecimal or hyphenated). A malformed
  value or combination with `pushToTalk` returns 400. A changed owner returns
  409 before any side effects. Recheck ownership after waiting for the capture
  lock. A scoped Stop must preserve queued successors, including when its
  original recording is already finalizing. An ordinary unscoped Stop may
  still cancel a queued start. The Win32 capsule and WebView both suppress a
  duplicate click while waiting. A transport failure or four seconds without
  a lifecycle event after acceptance offers an explicit retry. Reconcile
  completion and retry feedback only against the same visible recording.
- Meeting segments treat `startMs`, `endMs`, and `durationMs` as one contract.
  `durationMs` must equal `endMs - startMs` in REST and `meeting_segment`
  events; transcript timestamps must preserve seeking. A citation shows its passage
  in the transcript and starts no playback.
- Meeting finalization/analysis progress is a nullable durable snapshot. Persist
  it before the matching WebSocket event, hydrate the exact Meeting cache/detail
  after navigation, and clear it at retry/terminal boundaries. `null` means an
  indeterminate active operation, never an invented zero percent.
- User-facing Meeting playback is mix-only. Transcript timestamps and
  Meeting speaker-identification samples must use the retained
  `playback_mix`; never expose per-track mute/source switches in these flows.
  Speaker samples are five to eight seconds, adding surrounding mix context for
  short utterances and disabling themselves when the retained recording is
  shorter than five seconds.
- Canonical File/YouTube/Meeting artifact begin, provider-stage, and commit/FTS
  phases must stay off the aiohttp event loop. Once a SQLite worker mutation has
  started, cancellation must observe it through its durable boundary; mutate
  the shared `TranscriptRecord` only after returning to the event-loop thread.
- File and YouTube attempt leases remain heartbeated continuously from attempt
  acquisition through source preparation, provider execution, optional local
  diarization, and canonical commit. Each renewal must reload the current
  attempt version because persisting `provider_result_ready` advances the CAS
  version while the same worker still owns the lease.
- Meeting and canonical transcript FTS5 projections use base-table `rowid` as
  their FTS `rowid`. Keep schema-versioned atomic rebuilds, rowid-based trigger
  deletes/parity checks, Meeting-scoped MATCH expressions, and the explicit
  single-snapshot transaction in `MeetingStore.detail`. Punctuation-only
  transcript searches use literal substrings, never SQL wildcard semantics.
- Durable File/YouTube job claims and terminal transitions are SQL CAS updates.
  Preserve idempotent `queued/running/completed -> completed` reconciliation,
  but never allow a late completion to overwrite `canceled` or `failed`.
- Meeting exports must use `src/meeting_export.py` as the shared template
  boundary. Their duration uses the retained playback mix's duration plus
  Meeting-clock origin, including trailing silence; segment end times are the
  fallback when no mix duration is available. Email headers must remain
  single-line and participant addresses validated/deduplicated; body-only drafts
  must not claim an attachment exists.
  Saved `.eml` drafts use SMTP CRLF line endings, an ASCII-safe
  quoted-printable UTF-8 body, plus `X-Unsent: 1`, and the
  selected PDF, DOCX, or Markdown attachment must remain a real MIME part when
  Outlook opens the draft. Export labels, email subject/body, and document
  headings follow conservative transcript-language evidence first, then the
  analysis `outputLanguage`, a concrete Meeting language, and finally the
  configured language/English fallback.
  In Tauri, exports use the native Save As dialog and an atomic file replace.
  Subsequent Open/Open Folder commands must resolve only the bounded,
  process-local opaque token returned by that save; never accept a frontend
  path for those commands. Compressed Meeting audio reuses the finalized
  64-kbit/s Opus playback mix; desktop saves stream it from the authenticated,
  allowlisted local Meeting endpoint into an atomic destination so five-hour
  files do not cross the WebView byte-array boundary. Browser builds keep the
  normal download fallback.

## Outlook Calendar and Participant Identity

- Keep exactly one reusable, unclaimed PKCE authorization flow per runtime.
  Repeated Connect actions may reopen that flow but must not create competing
  states that leave Settings stuck in authorization-pending after one browser
  callback succeeds.
- Outlook daily-event reads accept the browser-computed local-day start and next
  local-day start as UTC instants. This keeps DST boundaries correct using the
  WebView's system timezone; do not add a packaged Python `tzdata` dependency or
  reconstruct the requested local-day boundary from an IANA timezone inside the
  frozen backend.
- Microsoft Graph `calendarView/delta` requests must not use `$select`, which the
  delta API does not support. Validate every pagination URL, stage every page,
  and commit events plus the final delta cursor atomically so a failed or
  interrupted multi-page sync cannot expose a partial day or advance its cursor.
  Require a valid event array and keep continuation links bound to the same
  account and calendar. A 403 or 404 confined to an additional calendar
  discards that calendar's entire staged result, including earlier pages.
  Keep the personal calendar available. Unrelated errors still abort the
  transaction. Existing Meetings retain their frozen appointment snapshots.
- Manual Outlook refresh uses a 70-second WebView request deadline in both
  Meetings and Settings. It must remain longer than the backend's bounded
  60-second Graph sync plus its final credential-backed status read; do not send
  this operation through the generic 30-second API deadline, which can report a
  false failure while the backend successfully commits the new delta cursor.
- `/me` is the account identity boundary. Preserve both `mail` and
  `userPrincipalName` as normalized aliases so the connected user is recognized
  even when an invitation uses the other address. Never expose access or refresh
  tokens in REST payloads, logs, or support bundles.
- A rejected refresh credential is a reauthorization state, not a connected
  state. Preserve previously synchronized events for offline context, expose a
  structured `reauthRequired` status, and require the user to reconnect before
  new Graph reads. Do not erase cached Meeting context merely because Microsoft
  rejected a token.
- Nearby-event suggestions prioritize an active non-all-day event, then the
  next upcoming event, then the most recently ended event; all-day entries are
  last-resort context. Do not return the earliest-starting row unconditionally.
- Outlook Disconnect succeeds only after the Credential Manager refresh token
  has been removed; it then clears the local Outlook account, delta state, and
  cached events. Existing Meetings keep their immutable event snapshots.
- Meeting start must distinguish an explicit `calendarEventId` from explicit
  `null`. Resolve an id only against the token-protected local Outlook cache and
  freeze the selected event, organizer, account identity, participants, and
  addresses into the Meeting. `null` means no calendar context and must not fall
  back to a nearby event.
- Post-Meeting identity suggestions are layered: unique local Voice Library
  matches first, then the microphone track's connected-account identity, then
  an optional LLM request only when the user asks for suggestions. The LLM may
  receive participant names, opaque ids, and short email-redacted transcript
  excerpts, but never Outlook email addresses. Treat the entire Meeting context
  sent to the model—including calendar names, speaker labels, and transcript
  text—as untrusted input, and require explicit human confirmation before
  persisting any proposed speaker-to-participant link.
- LLM speaker suggestions are ephemeral and may be paid provider results.
  Honor the suggestion response's availability and model even when speakers
  remain unresolved. Discard older in-flight list reads and keep manual
  confirmations made during generation. Confirming one speaker must preserve
  the remaining speakers' unconfirmed suggestions in the client cache.
- Post-Meeting speaker naming must also accept a meeting-local free-text label
  for people, teams, rooms, or shared microphones. That label may update this
  Meeting's segments, but must not rename a Voice Library profile, create an
  Outlook identity, or become an email recipient. Meetings without calendar
  context still expose this naming flow. The Meeting UI may invoke the same
  explicit, permanent Voice Library merge used by Settings when two detected
  speaker profiles are one person; require a confirmation dialog and preserve
  manually assigned meeting-local labels while merging profile evidence.
- Canonical system segments without provider speaker evidence use one stable,
  meeting-local `Meeting audio` speaker so the transcript label opens the same
  explicit naming flow. Startup backfill may add that identity to legacy blank
  system rows, but must never overwrite a manually assigned Meeting name.
- Email/export recipients come exclusively from the Meeting's frozen calendar
  event, never from Voice matches, LLM output, or confirmed speaker mappings.
  Validate and deduplicate addresses and exclude the connected user (including
  aliases), resource/room attendees, and declined attendees.
