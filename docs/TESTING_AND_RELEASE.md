# Testing And Release

Last verified: 2026-09-08

This document consolidates test, smoke, installer, release, signing, and updater
notes.

Browser smoke processes write startup output into their temporary profile's
`browser-process.log`, never an undrained pipe that can stall Chromium startup.
CDP discovery yields the event loop while probing HTTP. The real File smoke
prints a bounded log tail and process exit status if CDP startup fails.
The real File smoke allows 45 seconds for browser startup and one fresh-profile
startup retry, selecting another installed Chromium browser when available.
Cancellation is terminal. No upload assertion or completed test is retried.

Tagged releases run the downloaded installer smoke with `-SimulateUpgrade`.
The overlay fixture restores the retired `backend/app/src/gemini_transcribe.py`
module from the v0.5.98 layout before rerunning the installer. Require its
removal, a ready backend after the overlay, preservation of the user-data
sentinel, and strict uninstall. Clean installation alone cannot detect stale
application files rejected by the backend's exact manifest validation.

The official workflow performs the app startup check on that downloaded,
installed candidate, and passes `-SkipSmoke` to the earlier packaging command
to avoid starting the staged app a second time. Standalone local builds retain
their default staged smoke. Publication requires the installed gate's successful
outcome and a complete passing report tied to the exact downloaded installer;
missing reports or failed startup, upgrade, frontend, media, support, cleanup,
or uninstall checks stop the release. The report is retained with draft
verification evidence even when that check fails. Startup failures must retain
bounded, redacted local diagnostics before cleanup, including failures before
the backend has opened its HTTP listener. Diagnose the same hash-bound installer
before rebuilding or raising startup timeouts.

## Test Value

Judge tests by the faults they detect, their resilience to harmless refactoring,
and how clearly a failure identifies the broken behavior. Test counts and line
coverage are not quality targets. Parameterize distinct input boundaries and
failure modes; avoid multiplying equivalent examples just to increase coverage.

Exercise application behavior, emitted artifacts, or actual configuration
contracts. Do not add source-substring checklists for function names, JSX,
CSS classes, or comments as substitutes for executing the relevant code.
Parsed manifests, deployment policies, privacy boundaries, and destructive
cleanup guards can be legitimate static contracts; retain them until equivalent
protection is demonstrated. Do not test library primitives or test-only stubs
without exercising application behavior.

Before deleting a duplicate, identify the retained behavior test. For important
regressions, confirm that the remaining suite fails against the original bug or
a deliberately introduced fault. Consolidate repeated setup without combining
unrelated behaviors into large tests that hide the cause of failures.

## Core Test Commands

Muse Voice Transcribe regression coverage is in `tests/test_meta_stt.py`.
It exercises real local aiohttp HTTP/WebSocket servers: multipart settings and
auth, PCM framing, cumulative previews, overlapping turn completion, endStream
drain, authentication rejection, disconnects, timeout, privacy-safe errors,
no retry, cancel-without-upload, model/language validation and upload limits.
Startup-race tests initialize the real Pipecat processor and use server-side
barriers at both WebSocket upgrade and handshake acknowledgement. They check
waiting audio and cancellation before client-session cleanup can hide leaks.
Run it together with audio-preparation, route-artifact, config and pipeline-stop
tests. Live Meta validation requires an explicitly configured `MODEL_API_KEY`
with Voice access; local protocol tests do not prove account entitlement or
recognition quality. No installer was built as part of this provider change.

Run from repository root unless specified.

The 2026-09 diagnostics/podcast work adds these focused checks and reproducible
performance experiments. Reports contain synthetic timings/counts, not user text:

```powershell
scripts\project-python.cmd -m pytest tests/test_podcasts.py tests/api/test_podcast_routes.py tests/test_database_search.py tests/test_health_projection.py tests/test_logging_opt_out.py tests/runtime/test_diagnostic_preferences.py tests/runtime/test_debug_logs.py tests/api/test_operation_diagnostics.py
scripts\project-python.cmd scripts/diagnostics/benchmark_debug_console.py --output tmp/debug-console-benchmark.json
scripts\project-python.cmd scripts/diagnostics/benchmark_diagnostic_logging.py --output tmp/logging-benchmark.json
scripts\project-python.cmd scripts/diagnostics/benchmark_health_projection.py --output tmp/health-benchmark.json
scripts\project-python.cmd scripts/diagnostics/benchmark_transcript_history.py --output tmp/history-benchmark.json
```

`scripts/diagnostics/smoke_diagnostics_runtime.py` validates startup with logging
disabled, actual operation logging after enabling, zero file growth after
disabling, and strict boolean input against an explicitly isolated backend port
and data directory. `benchmark_runtime_reads.py` measures ordinary read routes
without exporting responses. Both read their inert test token from
`SCRIBER_SMOKE_SESSION_TOKEN` and reject the production port.

The real Windows clipboard and Office probes are deliberately separate from
parallel tests: `tests/windows/test_clipboard_paste_latency.py` requires
`SCRIBER_RUN_WINDOWS_CLIPBOARD_SMOKE=1`; `tests/windows/test_office_text_insert_windows.py`
requires `SCRIBER_RUN_WINDOWS_OFFICE_SMOKE=1`. Run them serially. The clipboard
probe owns a hidden Edit target and preserves the prior clipboard; the Office
probe creates/discards its own document and restores focus if still owned.
It checks the main document and, on Word versions offering modern comments,
an unsubmitted draft followed by another dictation. Verify both the actual
field contents and the unchanged document and clipboard. The packaged
runtime check creates a UI Automation client without opening Word.
Source tests do not establish an installed-app target matrix by themselves.

The Windows real-browser job runs `scripts/smoke_chromium_dictation.py` in
its own disposable profile. It checks delayed clipboard access with synthetic
text, then verifies both direct insertion and the opt-in paste inside a real
input, textarea and editable chat surface. Each paste must replace a fresh
selection with one paste and one input event, without pressing Enter. Read
back the original Unicode text and DIB from Windows after clearing the local
snapshot cache. It reports the time from ready text to first and last
DOM input events separately from dispatcher completion. These measurements
exclude the provider and do not measure screen paint. A composer with its own
paste handler reads the event data again after 150 ms of work and must still
receive the text. On a workstation the command requires
`SCRIBER_RUN_CHROMIUM_DICTATION_SMOKE=1` and five minutes without user input.
It uses its own browser profile and restores the previous clipboard.
Use `tests/test_chromium_text_insert.py` locally for window, process,
revocation, partial-write and timeout behavior without desktop interaction.

Frozen validation must exercise the new RSS parser/DTD policy and Office's lazy
`comtypes.client.dynamic` path plus UTF-16 BSTR behavior, not merely import
`src.pipeline`. A fresh staged application must include every new first-party
module in the Git-derived application manifest. Runtime revision 8 invalidates
older interpreter caches lacking the explicit podcast standard-library imports.

Python (always through Scriber's project environment, never bare `python`):

Ruff is intentionally separate from the Windows test dependency closure.
Install the CI-pinned version once in Scriber's project environment:

```powershell
scripts\project-python.cmd -m pip install ruff==0.15.22
```

```powershell
scripts\project-python.cmd -m scripts.run_python_tests
scripts\project-python.cmd -m ruff check src tests scripts
scripts\project-python.cmd -m ruff format --check src tests scripts
# Focused directory check. For the full CI scope, see the python-typecheck job.
scripts\project-python.cmd -m mypy src\api src\core src\runtime src\data
```

The local suite launcher also runs the full Python checks in the Windows build
and meeting evidence scripts. With pytest-xdist installed
it uses `-n 4 --dist loadfile` for the whole suite or at least four paths.
Use `--serial` to opt out. Smaller selections, explicitly enabled Windows
hardware probes and environments without xdist default to a single process.
The launcher respects custom `PYTEST_ADDOPTS` except when serial execution
is requested or a hardware probe is enabled. For individual tests and
other pytest options use `scripts\project-python.cmd -m pytest <path>`.
CI specifies its own worker count. Worker processes never invoke the launcher.

The four Python jobs assign whole files using the weights in
`scripts/ci/shard_pytest_suite.py`. Each job lists the files without importing
the entire suite. The real-repository test in `tests/test_shard_pytest_suite.py`
compares that list with pytest collection. Keep this check when changing test
discovery. To run it independently, use
`scripts\project-python.cmd -m scripts.ci.shard_pytest_suite --shard-index 1 --shard-count 4 --verify-only`.

On 2026-12-25, three local comparisons with `df25226e` timed each job from
launch through exit, one job at a time with four workers. The longest of four
jobs took 161, 104 and 130 seconds before cleanup and 88, 68 and 81 seconds
afterwards. Each partition covered the same 6,330 cases as the updated full
suite, including 22 skips, with no duplicates. The original suite had 6,548
cases, including 166 for the retired installer study. These runs include
test discovery but exclude runner setup, the separate host-profile smoke and
other GitHub jobs. Machine load varied substantially.

For a new project environment use the official Windows x64 CPython 3.15.3
installer and run these commands at the repository root.

```powershell
py -3.15 -m venv venv
venv\Scripts\python.exe -m pip install -c requirements-test-constraints.txt pip==26.2.2
venv\Scripts\python.exe -m pip install --find-links packaging/wheels/cp315 -c requirements-test-constraints.txt -r requirements-base.txt -r requirements-test.txt
scripts\project-python.cmd -m pip check
```

Install the CI test tools from `requirements-test.txt` and resolve the complete
Windows CPython 3.15.3 graph through `requirements-test-constraints.txt`. The
constraints file closes all direct and transitive versions used by the full
suite without changing the broader application dependency policy. Pytest, real-browser
integration and mypy run in separate Windows jobs with their own validated environments.
The pytest job restores and validates the locked Profile B FFmpeg
release artifact, and replaces every inherited provider credential with an
inert test sentinel before application modules load. The full suite therefore
does not depend on a developer `.env`, local media tools, or real API keys.
Ruff remains an independent, lightweight Ubuntu gate that installs only
`ruff==0.15.22` and intentionally stays out of `requirements-test.txt`. Lint
and formatting are enforced without a debt baseline across all maintained
Python in `src`, `tests`, and `scripts`. The [Python typecheck job](../.github/workflows/python-full-suite.yml)
adds individual modules to the four directories above and defines the full scope. CI
also pins the pip resolver version and validates the complete test environment
with `pip check`.

The [Windows setup action](../.github/actions/setup-windows-python/action.yml)
reports `image`, `cache` or `install`. A missing or damaged restore falls back
to the official pinned installer. Only the full pytest job on a push to
`main` seeds `scriber-cpython-v1`. Its first run can still pay the installation
cost. After a successful release the detached maintenance job fills a missing
`scriber-backend-runtime-v1` entry for future tags. A first miss can still use
the exact internal ZIP. If a damaged immutable entry repeatedly fails
validation, verify its exact key and ref in the logs and evict just that
`main` entry before the next trusted producer runs.

Use `pytestmark = pytest.mark.usefixtures("controller_database")` in Web API
modules that start real controllers. The [fixture](../tests/conftest.py)
copies a checkpointed empty schema to a fresh file for each test, binds
`SCRIBER_DATABASE_PATH` and the already-imported `src.database._DB_PATH`
to that file, and closes cached connections before and after the test.
Setting only `SCRIBER_DATA_DIR` after import leaves the transcript path
unchanged and allows workers to share the checkout's database and audio
lease. Close persistence stores after controller cleanup. Schema creation
and migration tests still need their own initial database state.

Ruff's `RUF006` catches a bare discarded `asyncio.create_task(...)` result, but
cannot prove ownership when task creation is hidden inside scheduler callbacks.
Intentionally concurrent runtime work must therefore use
`src.runtime.task_supervisor.AsyncTaskSupervisor`; its focused tests cover
retention, exception observation, cancellation before the first scheduler step,
zero-budget cancellation, worker-thread admission, and the sealing shutdown
barrier in addition to the static Ruff gate. ONNX route tests additionally keep
parallel download scopes isolated and reject worker progress arriving after app
cleanup.

`tests/runtime/test_cancellation.py` pins the boundary contract for work an
executor cannot abandon: a durable mutation finishes before cancellation is
delivered, repeated `Task.cancel` still waits for that boundary, and a
mutation that fails while its caller is cancelling reports `CancelledError`
with the failure logged rather than letting an unexpected exception escape a
shutdown path. Both helpers install adversarial loop exception handlers in
tests: cancel plus worker failure, including repeated cancellation, must produce
zero unobserved `shield`/Future exception contexts.

`tests/test_meeting_api.py` also pins Meeting capture settlement at the public
HTTP seam: invalid start commands fail before admission; repeated cancellation
cannot skip cleanup or lease release; and Stop reserves a finalizer before
native shutdown, commits `finalizing`, opens the worker gate, then delivers the
pending cancellation. The real SQLite-lock cancellation test observes task
completion with a bounded `asyncio.wait`, then checks `CancelledError` separately;
its observer must not inject another cancellation through `wait_for`. The
ten-second settlement guard permits Windows CI scheduling delays while still
rejecting stranded work and retaining all lease/finalizer/recorder assertions.
`tests/api/test_meeting_capture_routes.py` registers the extracted start,
pause, resume, and stop routes, proves normalization into one immutable start
command, pins the four-method controller port, and verifies that `create_app`
resolves all four endpoints to domain handlers rather than nested composition
handlers.
`tests/api/test_meeting_workspace_routes.py` sends all eight collaborative
workspace operations through the isolated aiohttp boundary, pins the exact
`MeetingStore` collaborator surface, and proves `create_app` resolves each
method/path pair to the domain module.
`tests/api/test_meeting_processing_routes.py` sends reprocess, finalize/retry,
and analyze commands through the isolated aiohttp boundary, rejects malformed
command fields before admission, pins the exact three-method controller port
and its route-owned outcome type, and proves all four registrations resolve to
the domain module.
`tests/api/test_meeting_artifact_routes.py` sends playback, exports, email
preview, and RFC 822 draft requests through the isolated aiohttp boundary,
pins the exact two-read MeetingStore collaborator, and proves all five
registrations resolve to the controller-free domain module.
`tests/api/test_meeting_catalog_routes.py` sends list, detail, DELETE, and the
POST discard alias through the isolated aiohttp boundary, pins the exact
three-method controller port and outcome type, proves composition wiring, and
repeatedly cancels discard while workspace removal is blocked to verify that
every owned cleanup step settles before cancellation is delivered.
`tests/api/test_meeting_readiness_routes.py` sends strict device-test input plus
capabilities and audio-inventory reads through the isolated aiohttp boundary,
pins the exact three-method controller port and route-owned outcome, and proves
that `create_app` resolves all three endpoints to the domain module.

The focused `tests/api/test_*_routes.py` suites exercise each extracted route
module against lightweight stubs, then locally pin its complete structural port
against the real controller or service, including boundary-critical route-owned
DTO return types. The shared fixture contains only signature-reflection
mechanics: method/property allowlists remain in their owning domain test, so
there is no central port catalogue. Outlook Calendar has no controller port but
still pins one for its calendar collaborator. Meeting Import and Voice
Component use request-resolved immutable bundles/providers instead of a broad
controller port, while each store/model/diarizer/admission collaborator still
has a domain-local structural Protocol pinned to the real adapter. Their wiring
guards send real aiohttp requests through `create_app`; renamed attributes,
sync/async drift, or an invalid dependency shape therefore fails before a
production request reaches it. The Voice Component guard additionally pins the
wiring's *granularity*: model status succeeds with no diarizer, enrollment
adapter, or settings-persist hook materialized. A future change that collapses
those providers — or resolves the persist hook eagerly instead of deferring it
to the erase route — fails at the public HTTP seam. Voice tests also exercise a
complete in-memory enrollment request and verify admission acquire/release,
native start/stop, profile persistence, capture-buffer clearing, and response
privacy. Meeting-import tests run against the real `MeetingImportStore` because
the assertion that matters is which durable state a job is left in after a
replayed PUT, a size mismatch, a repeated cancel, or an unreadable status after
the receive commit. File-job tests separately force cancellation before and
after enqueue, provider/settings changes across restart, commit-then-raise, and
an unreadable ambiguous commit. They require the admitted route/limits and the
owned source to survive whenever a durable row may exist. The matching YouTube
test repeats cancellation after enqueue and requires mapping, history,
artifact-parent creation, and exactly one scheduled task before delivery.
File Transcription route tests register that domain alone and exercise the
public multipart HTTP seam, bounded/repeated-cancel disk writes, media
preparation, redacted failures, workspace cleanup, the production controller
port, and the exact admitted provider route. Upload-policy tests separately
cover the 180 UTF-16-code-unit filename bound, Windows reserved-device names
and invalid surrogates, accepted media extensions, and immutable
provider-bound raw/final limits used by both File transcription and Meeting
imports. File tests also cover large declared video requests, extracted audio
above/below the admitted limit, parallel preparation with separate workspaces,
schema-1/2 compatibility, schema-3 video evidence, and partial-file cleanup on
disk exhaustion. Meeting imports retain their original-video bound.
WebSocket route tests register that domain alone and exercise the real aiohttp
upgrade, initial state event, ping/pong path, origin rejection, failed-initial-
send cleanup, and the exact four-member production controller port.
Live Mic route tests register that domain alone, exercise all six HTTP paths,
preserve active-toggle body semantics, pin the exact four-method controller and
provider-replay adapter contracts, and prove `create_app` resolves every path to
the domain module. Existing security, hotkey-stress, and provider-replay suites
remain the behavioral integration gates for runtime redaction, duplicate starts,
manual stop, and native activation binding.

Frontend:

Frontend tests exercise user interactions and observable state. TypeScript checks
own type correctness; avoid Python source snapshots for CSS values, class names,
SVG paths, and internal type spellings. Keep source checks when they enforce a
security, packaging, native integration, or performance contract that is not
covered by the behavior suites.

```powershell
cd Frontend
npm ci
npm run check
npm run lint
npm test
npm run build
```

`npm ci` installs the pinned Bun 1.4.3 package locally. When npm skips the Bun
postinstall, the launcher can use its matching native `@oven` dependency from
the same installation. Both paths check the local package version. No global
Bun installation is required. Node.js 26.12.1 remains the runtime for
Vite and npm command orchestration. `package-lock.json` remains the canonical
dependency lock, and an exact release `node_modules` cache hit already skips
installation. Bun and pnpm are faster installers in the separate comparisons;
this change retains the existing install/metadata/cache contract. Keep converted
Bun/pnpm locks in the separate experiments.

| Focused command | Scope and implementation |
| --- | --- |
| `npm run check:app` | `bun --check --tsconfig-override tsconfig.json` checks application sources, excluding test files. |
| `npm run check:tests` | `bun --check --tsconfig-override tsconfig.tests.json` checks both `.test.ts` and `.test.tsx` files plus `vitest.setup.ts`, with the test declarations enabled. |
| `npm run test:lib` | The Node wrapper discovers and sorts every `client/src/**/*.test.ts` file, then runs the local Bun executable with `test --isolate --parallel=4`. |
| `npm run test:components` | Node runs Vitest/jsdom in the `vmThreads` pool through `vitest.components.config.ts`. Two to four workers persist and load jsdom once. Every file receives its own VM context, jsdom window, storage and Vitest-managed module graph. |
| `npm run test:tooling` | Node exercises launcher discovery, cancellation, version checks, missing native binaries and the Vite startup dependency graph with isolated fixtures. |
| `npm run lint` | ESLint checks the full scope with zero warnings allowed and `--cache --cache-strategy content --cache-location node_modules/.cache/eslint`. Use `npm exec -- eslint . --max-warnings 0` for a full uncached pass. |

`npm run check` runs both type projects; `npm test` runs both behavior suites.
The logic wrapper fails if discovery finds no files or the Bun process fails.
It forwards `SIGINT` and `SIGTERM` received by the wrapper to its active Bun
child and waits for that child to close. Cancellation remains a failure even
when the child handles the signal and exits successfully. The launcher tests
use real parent-directed signals on POSIX; Windows uses explicitly identified
signal-event injection to exercise forwarding and actual child termination.
Those Windows controls do not establish console Ctrl+C delivery or handling
of an uncatchable forced termination of the wrapper.

Run the Vitest VM pool with at least two workers. A single worker batches
files into one shared context. `vitest.setup.ts`
therefore rejects reuse of a test file's global context. For serial debugging,
select the ordinary `threads` pool explicitly; it retains per-file isolation
with one worker:

```powershell
npm run test:components -- --pool=threads --maxWorkers=1
# Equivalent serial mode; test-file filters may follow either command.
npm run test:components -- --pool=threads --no-file-parallelism
```

Both forms were verified through the actual npm command on two existing
module/mock test files (14 tests), with the resolved pool `threads`,
`isolate: true`, and one worker. A single selected file is also supported by
the default VM pool. Do not combine a serial option with `vmThreads` when
running multiple files. Ordinary threads are also the reference option for
tests that depend on Node built-in errors sharing the test's `Error`
constructor; VM contexts have a separate realm.

ESLint and other compiler API consumers import `typescript` through the pinned
`npm:@typescript/typescript6@6.0.2` alias; Bun performs the package type checks.

The TypeScript 6/7-compatible configuration explicitly changes the previous
implicit ES5 target to ES2015, keeps `noEmit`, and leaves JavaScript generation
with Vite. `baseUrl` is removed, and `@/*` resolves through the relative target
`./client/src/*`. The configs fix `rootDir` to `.` and retain the existing
strictness, libraries and declaration scopes. Explicit
`noUncheckedSideEffectImports: false`, `useDefineForClassFields: false` and
`libReplacement: true` preserve the corresponding prior option behavior.
The two projects have separate TypeScript 6 build-info paths under
`node_modules/.cache/typescript6`; Bun's checker does not use those incremental
cache files.

Meeting review performance: `npm run benchmark:meeting-review` (from
`Frontend`) compares the indexed playback lookup with its linear reference,
including construction cost. `npm test` includes the deterministic timestamp
read and transcript-render ceilings, randomized overlap equivalence, current
edit-version handling, and pointer/focus prefetch deduplication. The component
test replaces virtualizer geometry because JSDOM has no layout; installed
WebView scrolling still belongs to the browser/Windows smoke gate.

`npm run benchmark:meeting-display` compares display projection against the
original map-and-copy reference for 100 updates to 12,000 synthetic segments.
It validates complete output equivalence, counts new display objects, and reports
initial projection cost separately from update timings. Tests require one label
resolution and one new display for a single changed segment, preserve reordered
rows and locale/speaker changes, and count real row duration-format calls:
20 keystrokes format 20 rows, an offscreen live append formats no existing row,
and playback crossing a segment boundary formats only the old and new active rows.
The row tests keep actual React markup and callbacks, mocking virtualizer geometry.

Shared UI performance: `npm run benchmark:formatters` compares cached and fresh
Intl date/number formatting. Frontend tests cover construction counts, locale
and option changes, bounded eviction, summary parser reuse, virtual-history
scroll work, changed row keys, independent idle preloads, and cancellation.
Summary contents tests additionally bound heading layout reads and verify
scroll jumps, layout shifts, table fallbacks and navigation targets.

Review follow-up: real-bootstrap preload tests delay microphone/settings reads
across saves and invalidation, including independent same-timestamp query writes.
Settings tests distinguish device-only failure from combined failure. Tray tests
exercise failed/stalled opened-listener setup and cleanup. Meeting prefetch tests
use the real QueryClient to check dwell, cancellation ownership, navigation,
observed queries, stale responses and cache reuse; a real-page fixture crosses
ten rows without starting detail requests. Review search checks 216 combinations
against the preserved filter reference and verifies unfiltered navigation.

Settings and logging UI: `npm run test:components` includes deferred-resource
and real-page Settings tests for independent loading, device failure, unmount,
request sharing, expiry and stale-cache races. The 1,200-row Debug Console test
uses the real virtualizer with JSDOM geometry and bounds key work on unchanged
refresh/scroll; log-message tests bound metadata traversal and closed-JSON
serialization while checking full redacted copy output. Run the browser smoke
with `--routes /settings,/debug --fast-tab-switch` for real DOM interaction.
Backend logging regression coverage remains `python -m pytest
tests/runtime/test_debug_logs.py tests/test_logging_opt_out.py
tests/runtime/test_diagnostic_preferences.py -q`; Windows lock-specific cases
run on Windows CI.

Typing and streaming isolation: Settings tests type into custom vocabulary, both
prompts and a custom OpenRouter model code. They require zero page-wide tooltip
renders (the former page rendered 22 per keystroke) and check debounced and blur
saves of the newest text, prompt reset, localized-default replacement and code
canonicalization. Live Mic tests stream 20 interim events, clock ticks and a
final without rendering the history toolbar, and type a history search without
rendering the recording stage. Notes tests type and save without rendering the
autosave owner and keep the restart-on-edit delay; the Meetings chat test allows
one composer render per keystroke and checks view persistence, sending and
clearing. For real-browser timing,
build baseline and candidate with `npx vite build --outDir <dir>` and run
`python scripts/diagnostics/benchmark_frontend_interactions.py --dist <dir>
--scenario <name>` with identical arguments. It serves that build against the
synthetic smoke backend in headless Chromium and reports in-page and CDP script
time per event, plus commits and committed fiber changes from a separate
instrumented run. Fiber props/state identity changes approximate rendering
work; they are not exact render calls or DOM mutations. In-page elapsed time
measures event processing, not time until displayed pixels; CDP reports script
CPU time. These are informational browser measurements, not WebView2 latency.

Slider and history follow-up: the Settings test drives drag and commit
separately, gates zero page-wide tooltip renders for 20 movements, and covers
save failure, newer drafts and a revert queued behind a pending write.
`virtual-transcript-history.test.tsx` uses 10,000 entries to require zero
visible-row callbacks during unrelated parent input; its existing real-scroll
and replacement-data checks remain. The Live Mic page test requires zero
virtualizer calls across 20 raw search edits and a live update on layout change.
Source gates assert that the extracted slider still awaits the parent's
authenticated Settings save callback. The browser diagnostic supports
`live-mic-history-search`, `file-history-search` and `youtube-history-search`.

Startup and tray: the component suite covers native access prefetch before
module completion, one shared bounded startup lookup, browser/overlay bypass,
and locale-before-render. Tray tests bound hotkey reads during status bursts,
reuse pending history only within an opening, retain fresh reads on reopening,
and reject stale status/history responses. Listener failure, stalled setup and
late cleanup are exercised. Rust tests cover unchanged status suppression and
every public status transition; shell source gates preserve launch/supervisor/
overlay ordering. These controlled tests prove work reduction and race handling;
they do not substitute for installed Windows cold-start and tray smoke results.

Long-file stitching: `python scripts/diagnostics/benchmark_transcription_merge.py`
checks exact words/warnings against the preserved reference before reporting
timing and traced alignment memory. Run `python -m pytest
tests/test_transcription_merge.py tests/test_transcription_merge_performance.py
tests/test_provider_transcript.py -q` for boundary behavior, randomized
equivalence and deterministic timestamp/normalization/memory budgets.

History read performance: `python scripts/diagnostics/benchmark_history_reads.py`
uses only a disposable SQLite database. Run `python -m pytest
tests/test_database_search.py tests/test_summary_html.py -q` for migration,
pagination, visible-text equivalence, and deterministic read-work budgets.
The normal browser smoke covers primary-tab switching and transcript actions;
use `--browser` to select Chromium on non-Windows development environments.

History write performance: `python scripts/diagnostics/benchmark_transcript_writes.py`
compares progress saves with unconditional FTS rewrites on a temporary database.
The database tests above gate parent-only changes and retain repair/rollback
coverage. Frontend tests also gate redundant upload notifications and unchanged
File history row models during copy feedback, with status-transition coverage.

YouTube browser handoff extension (from the repository root):

```powershell
node --test browser-extension\chrome\tests\shared.test.cjs
cd Frontend
npm run test:lib
```

The extension gate pins Manifest V3, the narrow YouTube-only content-script
matches, exact video-route parsing, and the credential-free versioned
`scriber://` payload. The frontend gate pins one-shot consumption into the
existing authenticated YouTube job request, including a query-only handoff
while the already-running app is still on `/youtube` and deferred consumption
while an earlier start request is in flight.

Use the exact Node.js 26.12.1 version from `.node-version`; CI and release builds
consume that pin, while `Frontend/package.json` declares the supported
`>=26.5.0 <27` range for local tooling. The frontend is a Vite-only WebView
build, so these commands do not start or produce a legacy Express server bundle.

For the desktop development path, use `npm run tauri:dev` from `Frontend`.
Tauri's `beforeDevCommand` runs `npm run dev:tauri`, which builds the current
`scriber-audio-sidecar` before Vite starts. Cargo's package has
`default-run = "scriber-desktop"`; do not bypass these contracts when checking
the Meeting microphone/loopback route, because a stale debug sidecar can make
that test disagree with the installed app.

Rust:

```powershell
cd Frontend\src-tauri
cargo test
```

The focused desktop-link gates are `youtube_browser_deep_link` and, on Windows,
`single_instance_guard_hands_a_valid_youtube_link_to_the_primary_instance`.
They reject ambiguous schemes/hosts/paths/query fields, keep raw title/channel
metadata out of the secondary-process message, and prove that a tray-hidden
primary instance receives both the queued request and restore signal.

Popup and recent-transcript regressions span the native shell, renderer, and
durable store. Run Rust library tests for preview ownership/revisions, native
rotation with real active-file/archive sharing locks, and bounded clipboard-open
retries without touching the user's clipboard; run `native-overlay-state.test.ts`
and `TrayPanel.test.tsx` for renderer ordering, every-show refresh, obsolete
responses, and visible-entry copy IDs.
`TrayPanel` layout checks must also use a real browser/WebView: at 386 pixels
wide and 668, 560, and 480 logical pixels high, verify all action bounds and
pointer hit targets, with no overflowing scroll container, for normal,
recording, update-available, error, and eight-item recent-history states.
Repeat at 100%, 125%, 150%, and 200% scale. The Rust tray work-area test checks
the corresponding native window bounds. Python gates include
`tests/data/test_transcript_artifact_store.py`,
`tests/api/test_transcript_routes.py`, and `tests/test_file_job_diagnostics.py`.
Logging changes also require the File/Podcast route and job tests plus
`tests/runtime/test_debug_logs.py`, `tests/runtime/test_support_bundle.py`, and
`tests/test_logging_opt_out.py` and `tests/runtime/test_log_clear_state.py`.
`tests/test_live_mic_continuation.py` and `tests/test_native_overlay.py` cover
successor initialization, canceled startup, and owner-aware lost-response
reconciliation. A corrupt canonical head must disable only its own tray entry;
healthy neighbors remain usable and copying still validates the selected head.
Use temporary stores and mocked providers.
These gates do not prove Explorer/WebView focus or clipboard behavior in an
installed build. A live shell smoke must identify the tested binary and avoid
forwarding its actions to an already-running installation through the
single-instance mutex. Do not replace the user's clipboard merely to test it.

Windows shell artwork uses one contrast-safe white-disc feather across the PE,
runtime window, normal tray, update, and recording states. The first command
extracts the original vector paths from the canonical favicon and renders every
ICO size independently; the second adds the tray state badges:

```powershell
scripts\project-python.cmd scripts\generate_windows_app_icon.py
scripts\project-python.cmd scripts\generate_tray_state_icons.py
scripts\project-python.cmd scripts\generate_windows_app_icon.py --check
```

After installing a build, verify the icon Windows receives from the live main
window, rather than inspecting only `icon.ico`. The smoke queries both native
large and small HICON states and rejects a stale dark feather, a low-occupancy
mark, or a badge state that lost the white disc. Optional PNG captures remain
under `tmp` for visual review. The large and small results must come directly
from `WM_GETICON/ICON_BIG` and `WM_GETICON/ICON_SMALL`; a SMALL2 or class-icon
fallback is diagnostic-only and indicates that explicit per-window assignment
regressed:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\smoke_windows_taskbar_icon.ps1 `
  -ProcessId <running-scriber-pid> `
  -OutputPath tmp\taskbar-icon-smoke.json `
  -CaptureDirectory tmp\taskbar-icon-smoke
```

The 2026-07-10 reliability/performance sweep passed `1099` Python tests with
`2` expected skips, the frontend type check and production build, `110` Rust
library tests, `27` Rust audio-sidecar tests, `cargo fmt --check`, and Clippy
with warnings denied.

### Managed endpoint safety

Local builds and full test runs are the default, including on managed Windows
hosts. `scripts/local_cargo.py` supplies the MSVC linker and a pinned Windows
SDK per user. Signing and cache publication stay on GitHub-hosted runners.
If endpoint protection blocks a target, stop local attempts and use CI for it.
Release automation and tests must not evaluate source strings, execute
AST-extracted function bodies, use encoded PowerShell commands, or pass
generated multi-line source through `powershell.exe -Command`. Reusable logic
belongs in reviewed, checked-in scripts invoked with fixed `-File` parameters.
The release stability tests include a source guard for these patterns.

Do not solve a behavioral detection with a broad exclusion for PowerShell or
the repository. Remove the suspicious technique first. A still-reproducible
benign alert may receive only an administrator-approved, narrow and
time-bounded exception for the exact detection pattern after review.

Frontend browser smoke:

```powershell
scripts\project-python.cmd scripts\smoke_frontend_browser.py --output tmp\frontend-browser-smoke.json --fast-tab-switch
```

Use `--layout` for screenshots with generated records and an isolated browser
profile. The auxiliary run checks the WebView tray, the four style previews,
keyboard navigation, the Stop target and Blue Wave at three input levels.
It also measures the recorder height and microphone position before, during
and after a long dictation, including a wrapped German provider name. The
interactive smoke for `/` and `/meetings` checks that the strings on both sides
of the microphone move with speech and that each ring of the Meeting sign follows
its own input while the other one rests. It compares checksums of canvas slices.
It never opens an audio device. Use Windows Quality Gates for the separate
native pixel renderer and IPC tests.

```powershell
scripts\project-python.cmd scripts\smoke_frontend_browser.py --layout de-dark --widths 1280 390 320 --auxiliary-windows --output tmp\overlay-de.json
```

Real-browser File-ingest smoke against production backend composition:

```powershell
scripts\project-python.cmd scripts\smoke_real_file_upload_browser.py --output tmp\real-file-browser-smoke.json
```

Unlike the broad synthetic frontend smoke, this narrow vertical slice runs the
real React/Vite File page in Chrome against `src.web_api.create_app`, the
extracted File Transcription handler, the real transcript database, and a real
`JobStore`. It requires two provider-bound queued jobs with separate owned
sources, preserves the File page, opens a transcript, and checks actual browser
back/forward mouse input. It also seeds legacy File failures without a retained
source, verifies German summary badges and fixed-size icons at 1280, 960, and
390 px, retries an upload through the detail view into a new durable job, and
preserves the original failed record. Optional `--evidence-dir` saves settled
screenshots. The synthetic File browser scenario additionally
holds two preparations, appends more files, leaves/reopens the queue, and checks
long-filename containment at 1280, 960, and 390 px plus reduced motion.
The same production browser run also
opens the production `/ws` route, requires its initial `state` event, sends
`ping`, receives `pong`, and verifies that composition resolves the extracted
WebSocket handler. The provider worker is deliberately held at the queued
boundary, so the result is not installed-Tauri or external-provider evidence.
`python-full-suite.yml` runs this smoke in its independent browser job and
uploads a separate JSON artifact; pytest publishes its JUnit report separately.

Frontend localization gates:

```powershell
cd Frontend
npm run check
npm run test:i18n
npm run build:webview
```

The i18n gate validates German catalog coverage for every literal `t(...)`
call, rejects empty translations and placeholder drift, and keeps the boot and
runtime locale storage keys aligned. The full frontend type-gate suite keeps
localized ARIA labels, internal routes, retry controls, credential links, and
Meeting safety contracts structural instead of depending on rendered English
copy.

To retain settled screenshots of the primary transcription workspaces alongside
the JSON evidence:

```powershell
scripts\project-python.cmd scripts\smoke_frontend_browser.py --routes "/,/youtube,/file" `
  --evidence-dir output\playwright\transcription-smoke `
  --output output\playwright\transcription-smoke\result.json
```

The smoke uses current Settings labels and credential dialogs, exercises real
hotkey/mode/autostart persistence, and treats critical React console errors as
failures. Its fast-tab gate also rejects any blank or loading sample while
switching among primary tabs; keep this enabled when changing routing, lazy
imports, layout remount behavior, Motion, or virtualized history.
When an evidence directory is supplied, the smoke captures Live, YouTube, and
File only after their finite entry animation settles and after resetting the
workspace scroll position.

## Important Test Areas

Backend contracts:

- `tests/contract/test_ws_events.py`
- `tests/contract/test_rest_contracts.py`
- `tests/test_web_api_security.py`

Mic/device:

- `tests/test_device_monitor.py`
- `tests/test_microphone_device_resolution.py`
- `tests/test_microphone_channel_selection.py`
- `tests/test_microphone_callback.py`
- `tests/test_mic_prewarm.py`

Pipeline/provider/runtime:

- `tests/test_pipeline_stop.py`
- `tests/core/test_provider_audio_formats.py`
- `tests/test_audio_prepare.py`
- `tests/test_pipeline_audio_prepare.py`
- `tests/runtime/test_provider_http.py`
- `tests/test_azure_mai_stt.py`
- `tests/runtime/test_provider_router.py`
- `tests/runtime/test_retry_scheduler.py`
- `tests/core/test_state_machine.py`
- `tests/core/test_provider_circuit_breaker.py`

Web/API/jobs:

- `tests/test_web_api_lifecycle.py`
- `tests/test_web_api_jobs.py`
- `tests/test_web_api_job_resume.py`
- `tests/test_web_api_reliability.py`
- `tests/test_web_api_timeouts.py`

Startup recovery tests capture registered tasks directly because completed tasks
may leave the running-task map before the startup scan returns. They also force
that ordering while preserving assertions on durable results and avoiding source
or provider replay.

Performance/packaging:

- `tests/perf/test_hot_path_tracer.py`
- `tests/perf/test_windows_autoresearch_contract.py`
- `tests/test_provider_replay_runtime.py`
- `tests/runtime/test_audio_frame_pipe.py`
- `tests/test_tauri_security_gates.py`
- `tests/test_tauri_stability_smoke_gates.py`
- `tests/test_local_polishing_runtime_packaging.py`

Local polishing focused gates:

```powershell
scripts\project-python.cmd -m pytest tests\test_local_polishing.py `
  tests\test_local_polishing_runtime_packaging.py -q

cd Frontend
npx tsx --test client/src/lib/local-polishing.test.ts
npx vitest run --config vitest.components.config.ts `
  client/src/components/settings/LocalPolishingSettings.test.tsx
```

The superseded V2 research path is retained as historical, fail-closed test
evidence. These commands are not a current training, quantization-comparison,
or publication workflow:

```powershell
uv run pytest tests/test_hf_v2_training_postflight.py `
  tests/test_hf_v2_final_evaluation.py `
  tests/test_hf_v2_final_evaluation_launch.py `
  tests/test_launch_hf_v2_final_evaluation_script.py `
  tests/test_v2_local_compact_evaluation.py `
  tests/test_compact_terra_judge.py `
  tests/test_hf_v2_release_job.py `
  tests/test_hf_v2_release_launch.py `
  tests/test_v2_q8_bf16_release.py -q
uv run ruff check src/scriber_polishing scripts tests
```

A V2 candidate may enter conversion/publication only when both the exact
300-case automatic comparison and the independent Terra-100 gate pass. A
failed or non-publication-grade result leaves V1 active and forbids the V2
claim, conversion job, public upload, and catalog switch. The 2026-08-01 V2
candidate failed both gates, so no attempt-15 job was started.

The packaging gate must cover unsafe-archive rejection, exact staged-file
membership, full manifest re-verification, and corruption rejection. The sole
LFM2.5 Production QAD-Q4_0 winner is public at immutable Hugging Face revision
`d64f8a14a09b2916000d969edd18bc411745e53a`. Release verification must prove an
anonymous download, exact byte verification, activation, one real Windows
runtime completion, and process cleanup. The selected artifact passed all 200
bound Long and 400 Short regression cases; the earlier 0-of-5 candidate is
historical failure evidence only.

The independent PRAXIST revenue gate is passed: on 2026-09-01 the owner
explicitly confirmed aggregate annual revenue of USD 0 including affiliates.
Third-party distribution must retain the exact attribution
`Praxist by Sapient Intelligence`.

QAD-Q4_0 is the only permitted product quantization. Do not add or run a BF16,
Q8, PTQ, or other alternative-quantization comparison as a release gate.

- Tauri bundle resources include the Python `backend/` resource tree. The Rust
  audio sidecar is bundled once as Tauri's install-root
  `scriber-audio-sidecar.exe` and is the standard live-mic capture/prewarm
  engine. `scripts\build_windows.ps1` prepares the Python backend sidecar before
  calling `tauri build`, then writes a generated minimal Tauri config overlay
  under `build\tauri-release-config\` with only the concrete app version and
  release-only overrides such as `beforeBundleCommand = null`. This keeps fresh
  CI runners compatible with Tauri's early resource-path validation while preserving the checked-in
  `beforeBundleCommand` for direct developer `npm run tauri:build` workflows.
- The same preparation builds the separate static
  `scriber-diarization-sidecar`, stages it under
  `backend\tools\diarization`, and generates its adjacent signed-build
  manifest. `build_windows.ps1` always runs the stdlib-only staged resource
  smoke; installer smoke repeats it against the installed resource tree. Both
  reject digest/size drift, incompatible `--version` or `--self-test`, dynamic
  Sherpa/ONNX/MSVC-runtime imports, and optional model files in the base app.
- Backend preparation also stages the locked llama.cpp b10158 Vulkan runtime
  plus CPU libraries under `backend\tools\local-polishing`. Verify its complete
  runtime manifest and `llama-server.exe --version`; confirm that neither Q8_0
  nor BF16 legacy weights, and no Production QAD-Q4_0 model weight, are present
  in the installer tree.

```powershell
scripts\project-python.cmd scripts\smoke_local_polishing_runtime.py `
  --root Frontend\src-tauri\target\release\backend `
  --output tmp\local-polishing-runtime-smoke.json
```

The Windows build runs this gate against the staged backend, and installer
smoke repeats it against the installed resource tree. Both runs verify every
manifest-bound byte, the b10158 version identity, Vulkan plus CPU fallback, and
the absence of bundled `.gguf` weights.

Focused worker resource checks:

```powershell
scripts\project-python.cmd -m pytest tests\test_diarization_worker_manifest.py `
  tests\test_diarization_worker_resource_smoke.py -q

scripts\project-python.cmd scripts\smoke_diarization_worker_resource.py `
  --root Frontend\src-tauri\target\release\backend `
  --output tmp\diarization-worker-staged-smoke.json
```
- `requirements-base.txt` pins the Pipecat/provider SDK combination used by the
  frozen backend runtime import gate. Pipecat, Deepgram, Speechmatics RT, and
  `speechmatics-agent-stt` must move together: unpinned Pipecat or provider SDK
  drift can break fresh CI runners. Pipecat 1.10+ reaches Speechmatics live
  only through Agent STT (`/v2/agent`, `linden-1`); the legacy realtime
  endpoint and `speechmatics-voice` are no longer used.
- The frozen runtime import gate also covers the AssemblyAI realtime Pipecat
  module and `onnx_asr`. This protects the installed AssemblyAI Universal-3.5
  realtime path and the bundled ONNX local-ASR path. The exact-module AST gate
  additionally requires every direct `pipecat.*` import under `src` to be in the
  frozen contract; revision 9 moves to Pipecat 1.14 (`loudness`, `sentencex`,
  `pipecat.utils.types`, no local `pyloudnorm`); revision 5 replaced Pipecat's deprecated task/runner aliases
  with the canonical `pipecat.pipeline.worker` and `pipecat.workers.runner`
  modules and includes the `audioop-lts` PCM RMS runtime, while preserving the
  revision-4 bounded YouTube holdout probe and revision-3
  `pipecat.transports.base_input` boundary.
- Runtime contract revision 11 adds the pinned `truststore` package for Podcast
  HTTPS. Both source and frozen import gates reject a missing package; the
  functional native-runtime gate creates its TLS client context and aiohttp
  connector, requiring certificate and hostname verification. Windows uses its
  native certificate-chain policy instead of weakening OpenSSL verification
  flags. This context is local to the Podcast client, with no process-wide SSL
  monkey patch. Dependency changes must remain identical in the release and
  test constraint files so an older cached runtime cannot omit the package.
- Runtime contract revision 14 adds `backend_runtime.startup_warmups`, which the
  application worker shares with the launcher. PyInstaller freezes the launcher
  as the entry script, so the application must never import
  `backend_runtime.launcher`. A source run cannot show that mistake;
  `tests/test_backend_layered_runtime.py` checks it.
- Runtime contract revision 13 checks the direct import of
  `pipecat.services.stt_latency` used by Azure MAI and local ONNX in both
  the development environment and the frozen Windows runtime.
- Runtime contract revision 12 declares the existing pinned `soxr` dependency
  for Cohere's streaming resampler. The runtime probe converts one second of
  generated silence from 48 to 16 kHz and checks the bundled `nemo128` feature
  extractor on CPU. It needs no microphone, Hub connection or model weights.
  Run `tests/test_cohere_model.py` and `tests/test_cohere_transcribe.py` for
  offline download, session, token, resampling and chunk-boundary coverage.
  Real inference requires the separate verified Q4 download in Settings.
- Provider tests for custom Pipecat services must run with deprecation warnings
  promoted to errors and assert complete Pipecat `STTSettings`. Lifecycle
  coverage also verifies that only the expected Windows Proactor WinError 10054
  cleanup callback is suppressed and unrelated loop errors are forwarded.
- Live-mic post-processing coverage should include prompt-template tests,
  Settings payload typing, and Rust global-hotkey dispatch tests. The expected
  behavior is a second shortcut that posts to
  `/api/live-mic/toggle-post-processing`; the normal shortcut must keep plain
  output. Debug coverage should also verify that post-processing diagnostics are
  exposed only as redacted metadata through the Debug Console, hot-path metrics,
  and support bundles.
- Provider-audio tests must resolve an exact provider/route/model key, keep
  batch and realtime formats separate, reject generic OGG/WebM codec inference,
  reject inactive/custom/unknown routes, prefer an allowlisted original, and
  verify generated derivative cleanup plus upload bounds. Pipeline coverage
  must reject mismatched frozen capability revisions, unverified formats,
  changed prepared files, and provider-session creation before those checks.
- Provider HTTP transport tests run a local aiohttp server and verify sequential
  connection reuse, one-loop ownership, idempotent close, canonical request
  chunk markers, and absence of URL paths, queries, and bodies from retained
  diagnostics. Retry tests must keep a possibly accepted provider request, and
  a returned result whose first durable provider-stage write failed, from being
  replayed automatically. JobStore tests must distinguish YouTube's planned
  caption fallback, selected execution route, and matching executed route.
- Hot-path replay contract tests keep the deterministic PCM fixture identical
  across Microsoft, Soniox, and Speechmatics, require exact external observer
  hash/length and QPC binding, and validate p50/p90/p95/max/variance/failure
  aggregation without inventing failed values. Rust/Python frame-protocol tests
  keep the zero-length EOS control record and ordered stop/encoder-tail markers
  aligned, including Python acceptance and downstream drain through EOS. Rust
  sidecar tests also prove that preparation queue overflow invalidates only the
  derived candidate while the authoritative capture stream remains complete.

## Compact NumPy packaging gates

The frozen Windows backend uses the tracked
`numpy-2.5.5+scriber.noblas.1-cp315-cp315-win_amd64.whl`; the development and
build venv intentionally continue to use public NumPy `2.5.5`. Validate the
artifact and its extraction contract before investigating PyInstaller:

```powershell
build\venv-py315\Scripts\python.exe scripts\validate_numpy_noblas_wheel.py `
  --lock packaging\wheels\numpy-noblas-wheel-lock-v1.json `
  --wheel packaging\wheels\numpy-2.5.5+scriber.noblas.1-cp315-cp315-win_amd64.whl

build\venv-py315\Scripts\python.exe -m pytest -q `
  tests\test_validate_numpy_noblas_wheel.py `
  tests\test_smart_turn_mel.py `
  tests\test_backend_runtime_import_check.py `
  tests\test_backend_layered_runtime.py `
  tests\test_release_adaptive_cache_workflow.py
```

The authoritative byte length and SHA-256 live only in
`packaging/wheels/numpy-noblas-wheel-lock-v1.json`; do not duplicate or infer
them from a developer wheel. The validator checks every RECORD entry, runtime
and metadata versions, exact `cp315-cp315-win_amd64` tags, licenses, expected
PYDs, absence of bundled DLLs, and absence of BLAS/LAPACK/GFortran PE imports.
Extraction additionally rejects absolute, parent-traversing, drive/colon, NUL,
duplicate-target, symlink, and non-empty destination cases. Rebuilding uses
`scripts/build_numpy_noblas_wheel.ps1`; two independent clean builds must
produce identical shipping bytes before the lock may change.

After a real sidecar build, run the frozen executable probe rather than relying
only on the venv tests:

```powershell
Frontend\src-tauri\target\release\backend\scriber-backend.exe `
  --runtime-import-check
```

The frozen import gate includes `wave` and Windows `winsound`, which are needed
for the bounded Meeting device-test tone even though they are standard-library
modules. The installed desktop smoke also rejects Rust panic headers in its own
shell stderr, including panics from background IPC clients while backend health
still reports ready.

## Python 3.15 runtime selection

The default build uses official Windows CPython 3.15.3 x64 with JIT disabled
(`Official` / `Disabled`). Its tail-call interpreter is enabled by the upstream
build. The choice is fixed when building the application.
The Tauri supervisor removes inherited `PYTHON_JIT`, `PYTHON_GIL`, and
`PYTHON_TLBC`, sets the manifest-bound `PYTHON_JIT=0`, and the frozen backend
fails closed if version, cache tag, DLL hash, runtime lock, flavour, tail-call
state, or JIT expectation differs from the packaged policy.

The Windows installer also ships the GIL build's `abi3t-compat/python3t.dll`
beside `python315.dll`. The dual-ABI cryptography extension needs this shim.
PyInstaller 6.22.3 [misses its directory](https://github.com/pyinstaller/pyinstaller/issues/9562).
The official build pins the shim's digest and exercises the frozen
`cryptography.fernet` and Google STT imports before packaging.

The CP315 wheels for ONNX Runtime, loudness and sentencex are built from
upstream sources for Windows x64. `packaging/wheels/cp315/manifest.json`
records the source identities, build provenance and exact wheel hashes.
Quality setup validates the bytes before it restores a venv. The release
cache key also covers the complete wheel set. Pass this directory to pip
when creating the wheelhouse. Offline installations use the wheelhouse
alone. Keep the separately qualified no-BLAS NumPy wheel in its parent
directory so pip selects public NumPy for development and analysis.

The x64 ONNX Runtime 1.32.0 CPU libraries and notices occupy 43.68 MiB
in the CP315 build (37.82 MiB in v0.5.169). The 44 MiB component limit
includes the required C API and Python bindings. The overall runtime
and installer budgets are unchanged.

To reproduce the three native wheels, start from a clean GitHub-hosted
Windows x64 runner with the exact official interpreter. Keep all third-party
builds separate from release jobs and compare the new hashes before replacing
any artifact.

1. For loudness and sentencex use Windows Server 2022, pip 26.2.2, NumPy
   2.5.5 and the source URLs including their SHA-256 fragments from the
   manifest. Run `python -m pip wheel --no-deps --wheel-dir dist <source>`
   for each. Set `CMAKE_GENERATOR=Visual Studio 17 2022` and
   `CMAKE_GENERATOR_PLATFORM=x64` only for loudness.
2. For ONNX Runtime check out the manifest's Microsoft commit. Use the x64
   MSVC developer environment, Git long paths, CMake 4.5.1, Ninja 1.13.2,
   NumPy 2.5.5, packaging 26.2, setuptools 84.2.1 and wheel 0.48.0. Upstream
   sets its own pybind build dependencies during configuration. Run the
   following command from the upstream tree and collect the wheel from
   `build/Windows/Release/dist`.

   ```powershell
   python tools/ci_build/build.py --build_dir build/Windows --config Release `
     --build_wheel --skip_tests --parallel --compile_no_warning_as_error `
     --cmake_generator Ninja --cmake_extra_defines `
     onnxruntime_BUILD_UNIT_TESTS=OFF onnxruntime_USE_TELEMETRY=OFF
   ```

3. Check both dependency sets with `pip check`. The built-in
   `mul_1.onnx` CPU smoke must multiply its input by the model's fixed
   3×2 weights (1 through 6). The [separate Windows validation](https://github.com/MyButtermilk/Scriber/actions/runs/50190241601)
   corrects the producer job's initial square-of-input expectation and
   runs this check on both NumPy variants. Also compare the full SmartTurn
   feature tensor and prediction with the procedure above.

The separate `python-runtime-ab-v1` research profile may compare A13, O0/O1,
C0/C1, T0/T1, and the non-release K0 calibration. Build inputs are bound by
`packaging/cpython-windows-runtime-input-lock-v1.json`; custom builds are
offline after provisioning and use the unchanged CPython `v3.15.3` source,
LLVM 21.1.4, ClangCL, ThinLTO, and the upstream PGO job. Run the evaluator
through `scripts/perf/python_runtime_ab.py`. Never promote JIT, Clang/PGO, or
the tail-call interpreter from a microbenchmark. A candidate must pass every
installed FastLocal/FullLocal latency, correctness, CPU, RSS, idle, and UX
guardrail in the profile. Statistical equality resolves to official before
custom, JIT off before on, and non-tail before tail; no clear winner means O0.

The previous CPython 3.14 AMD screening selected O0. C0's frozen-startup p50 gain was
3.56% (below the 5% floor), its App UX p50 was 5.69% slower, and 11 of the 48
canonical provider p50/p95 metrics regressed by more than 3%. All provider
series contained five capture-attested samples with zero failures, and the
pre/post runtime and App UX attestations were stable. The ordinary B6
`benchmarks/results/baseline.json` does not contain the newer canonical
provider metrics and must not be overwritten for this experiment; use the
profile-bound O0 reference for runtime comparisons.

The follow-up T0 packet used a clean ClangCL 19.1.7 ThinLTO/PGO/tail-call
runtime, fresh O0/T0 payloads from the same source content, byte-identical
desktop/audio binaries, one App UX sample for each of nine scenarios, 5
warmups plus 30 rotated frozen-startup samples per runtime, and five samples
for each provider/duration series. T0 improved startup mean/p50/p95 by
3.95%/4.32%/3.17%, but its App UX p50 was 9.69% slower and its composite App UX
score 3.89% slower. Five of the 48 protected provider values regressed, with a
27.93% worst case. The profile and an independent evaluator recheck therefore
selected the O0 fallback with `productionPromotionAuthorized=false`.

After candidate rejection, the selected fallback can still be measured from a
fresh installed tree with
`scripts/run_python314_o0_full_local_correctness.ps1`. The runner binds the
installer, commit, source-tree digest and runtime attestation, collects the
complete FullLocal App-UX/provider packet, validates the exact sample plan, and
strictly uninstalls. Its output is deliberately correctness-only:
`promotionEligible=false` and `productionPromotionAuthorized=false`. It cannot
stand in for the two clean-install/reboot AB/BA blocks or the same-source A13
anchor required to promote an optimized runtime.

For the historical PyInstaller 6.20 frozen backend, O1/C1/T1 failed
closed: PyInstaller's isolated embedded-interpreter configuration ignores
`PYTHON_JIT`, while CPython 3.14.9 exposes no supported post-initialization JIT
setter. Do not weaken isolation by enabling every Python environment variable
or claim that a source-runtime JIT probe represents the packaged app. The
JIT-off O0/C0/T0 family remains measurable; use
`scripts/measure_frozen_backend_import_startup.py` only as AMD screening
evidence, never as the installed user-latency promotion gate.

Runtime changes invalidate Python venv, wheelhouse, frozen-runtime and composed
backend caches through the exact Python version, cache tag, runtime lock,
runtime policy, constraints and NumPy lock. Frontend, FFmpeg, QuickJS, audio,
diarization, Cargo and other unrelated caches remain reusable. The first tag
after the transition must take a cold backend path; do not create a warm-up
release.

Use the published v0.5.169 installer at
`e33abde8590a64d5430bc9ded37ffbba8e4e80c9` as the CP314 upgrade baseline.
Its asset identity and exact obsolete paths are pinned in
`packaging/python-315-upgrade-from-v0.5.169.json`. Run
`scripts\project-python.cmd scripts/validate_python314_upgrade_manifest.py --manifest packaging/python-315-upgrade-from-v0.5.169.json`.
The historical CP313 baseline remains available through `-BaselineTag v0.5.47`.
By default `scripts/run_python314_upgrade_acceptance.ps1` installs
the verified v0.5.169 binary, creates a data sentinel, overlays the CP315 candidate,
compares the resulting program tree byte-for-byte with a clean candidate
installation, and proves that strict uninstall preserves user data. Wildcard
or recursive installer deletion is forbidden; directory cleanup is exact and
non-recursive.

NSIS overlays never remove files on their own, so every release whose frozen
payload drops or renames files needs exact tombstones for the last published
installer. `packaging/overlay-upgrade-from-v0.5.138.json` covers the Pipecat
1.14 and dependency updates: NLTK, its Punkt data and `regex` are gone, and
the cryptography, pipecat-ai, pydantic, speechmatics-rt and tqdm metadata
directories carry new versions. List both installers with `7z l -slt`,
take the backend files present only in the published one, and add one
`Delete` per file plus child-first non-recursive `RMDir` lines for the
directories the candidate no longer ships.

The probe must report the exact custom NumPy version, `blas` and `lapack` as
`none`, successful numerical probes, and no OpenBLAS file. Also inventory the
tree directly; `backend\_internal\numpy.libs`, public
`numpy-2.5.5.dist-info`, and every `*openblas*` file must be absent, while
`numpy-2.5.5+scriber.noblas.1.dist-info` and its licenses must be present.

Since Pipecat 1.12 sentence segmentation uses the `sentencex` rules embedded
in its wheel, so a runtime-cache miss no longer prepares NLTK Punkt data. If a
CI build reports a failure for `pipecat.utils.string.match_endofsentence`, the
frozen bundle either lacks the `sentencex` extension or loaded NLTK.

SmartTurn equivalence is stricter than a smoke test. Compare all `64,000`
float32 feature values, final probability, and boolean prediction against a
public-NumPy H16 environment, then enforce median and p95 end-to-end budgets.
For language retention, use real German `de-DE` audio and compare normalized
transcript recall/WER as well as H16/H17 transcript identity. English routing
tests do not substitute for an English acoustic fixture, and a German-only
model fixture must never be reported as English acoustic evidence.

For a same-version H16-to-H17 upgrade, do not use
`smoke_windows_installer.ps1 -SimulateUpgrade`: that installs the same artifact
twice. Install the exact H16 artifact first, preserve a data-directory sentinel,
overlay H17, and compare the complete installed tree against the clean H17
staged payload. The authoritative H16 research artifact is `83,403,090` bytes
with SHA-256
`293491946b5814dc99e9cdc78771b6ee7287c5527424f2e34a05acbd16579b83`.
Any extra former NumPy file is an upgrade failure. Afterward, strict uninstall
must leave no install files, processes, or matching HKCU uninstall entry while
preserving the data sentinel.

The H17 measurement used bzip2 and one preserved H16 baseline. Its staged
payload is `172,170,061` bytes/`539` files and its frozen backend is
`153,183,611` bytes/`536` files. The final bundle is `78,408,598` bytes with
SHA-256 `fcb48cf4eb7abd28714a05dec74d3616b7f8db3d22156208022528b9f92a99bc`;
always record a new size and hash after changing `installer-hooks.nsh`.

## Installer Builds

`src/version.py` is the leading release version. `scripts\sync_version.py`
copies that value into the frontend package metadata before building and keeps
`Frontend\src-tauri\tauri.conf.json` pointing at `..\package.json` for direct
developer builds. Cargo package metadata intentionally stays on a stable
internal version so patch-only app releases do not invalidate the main Rust
release cache. `scripts\build_windows.ps1` passes the concrete app version to
Tauri through a generated release config, and the Rust shell passes that same
version to the Python backend through `SCRIBER_VERSION`. In GitHub Actions tag
releases, the sync step must match the `v*` tag; if `src/version.py` still
contains an older version, the signed release build fails instead of silently
publishing an installer with the wrong version.

The checked-in `Frontend/src-tauri/windows/installer-template.nsi` is the
reviewed Tauri CLI 2.12.4 template with one product-specific behavior change:
an NSIS-to-NSIS manual version upgrade skips the destructive maintenance prompt
and proceeds as an overlay instead of first uninstalling the existing app. This
preserves existing Start-menu and taskbar pins plus the HKCU autostart entry,
matching the in-app updater. Same-version maintenance, downgrades, required WiX
migration, and the strict standalone uninstaller remain unchanged.
`tests/test_nsis_upgrade_state_preservation.py` binds the template/configuration
and both shortcut/autostart guards. When the Tauri CLI changes, rebase the
custom template from the matching upstream tag and review the Scriber delta
before updating its provenance header.

Fast local Profile B installer:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_windows.ps1 `
  -FastLocalInstaller `
  -RunInstallerFrontendSmoke `
  -RunInstallerMediaPreparationSmoke
```

`-FastLocalInstaller` enables Profile B media tools, sidecar cache reuse,
runtime dependency footprint checks, `-ParallelizeIndependentBuilds` and an
uncompressed installer by default. `-ParallelizeIndependentBuilds:$false`
builds one step after the other.
Without compression the installer-size limit is off unless `-MaxInstallerSizeMB`
is passed. Build metadata records the effective compression and marks these
artifacts as `devOnly=true`. Explicit `-NsisCompression zlib`, `bzip2`, `lzma`,
or `none` remains available for installer builds; GitHub signed tag releases
may set the `SCRIBER_NSIS_COMPRESSION` repository variable when a measured
packaging speed/size tradeoff is desired. GitHub non-tag cache/warmup builds
use `none` by default to reduce NSIS packaging time and are not affected by
`SCRIBER_NSIS_COMPRESSION`; use `SCRIBER_NON_TAG_NSIS_COMPRESSION` only for an
intentional non-tag packaging experiment. Because that artifact is deliberately
uncompressed and is not distributed, the workflow records its size but disables
the compressed-installer budget for `none` non-tag runs. Signed tag releases
continue to enforce the normal installer-size gate.
Treat non-tag cache/warmup timings as cache-health evidence, not signed-release
packaging evidence. The 2026-07-09 hot `workflow_dispatch` measurement
`28997179965` proved the heavy cache path by completing `build_windows.ps1` in
about `49.2s` with exact hits for backend sidecar, Rust build, Rust audio
sidecar, FFmpeg Profile B, frontend dependencies, and Tauri bundler cache.
That run used the non-tag packaging shape. A signed `v*` release still needs
its own timing review because default NSIS compression, updater signing,
GitHub release upload, and publication verification can be the dominant
remaining cost.

Typical output:

```text
Frontend\src-tauri\target\release\bundle\nsis\Scriber_<current-version>_x64-setup.exe
```

Broader local installed workflow smoke:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_windows.ps1 `
  -FastLocalInstaller `
  -RunInstallerFrontendSmoke `
  -RunInstallerMediaPreparationSmoke `
  -RunInstallerSupportBundleSmoke `
  -RunInstallerUninstallSmoke
```

The build wrapper passes its resolved release Python executable into the
installer smoke. Direct installer-smoke runs prefer `venv\Scripts\python.exe`
and only fall back to `python` on `PATH` when that environment is absent. This
keeps source-side smoke orchestration on the same pinned dependency set as the
release build; the installed binaries and bundled media tools remain the
artifacts under test.

Real file/YouTube workflow smoke, when credentials and network are available:

For YouTube sign-in recovery, run
`scripts\project-python.cmd -m pytest tests/test_youtube_login.py tests/test_youtube_session.py tests/test_youtube_download.py tests/test_yt_dlp_compat.py tests/api/test_youtube_routes.py tests/api/test_youtube_browser_session.py tests/test_web_api_security.py`
and `node --test browser-extension/chrome/tests/*.test.cjs`.
Frontend cookie filtering and import/clear behavior are covered by
`youtube-session.test.ts` and `YouTubeSessionSettings.test.tsx`.
The addon-free flow must open only an owned private Chrome/Edge window after a
click. Verify successful sign-in, user window close, cancel, timeout, app exit,
no browser, repeated start, stale completion, and automatic video retry. No
password or cookie may appear in status, logs or files. Complete a real Google
sign-in manually before claiming end-to-end browser recovery.
The official Store ID is `ilbdnbhdihacgkaedacmndeabbiondob`. The live listing
was 0.1.0 on 2026-10-04; publish the prepared extension 0.2.0 and verify its
permissions/handoff before releasing UI that recommends this new capability.
The browser handoff must wait for the optional session before starting a job;
test denied permission, unavailable/starting Scriber, foreign origin, wrong
video, missing app token, expired offer, replay, and clear/revocation. For the
extension UI test, grant only the optional YouTube/local-Scriber permissions.
Verify a consented real authenticated retry separately: an imported-cookie
status alone is not successful extraction, and bot challenges may still need
fresh cookies or an upstream YouTube fix. No local installation is implied by
these source tests.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_windows.ps1 `
  -FastLocalInstaller `
  -RunInstallerFrontendSmoke `
  -RunInstallerMediaPreparationSmoke `
  -RunInstallerRealMediaWorkflowSmoke
```

For the fastest local app-start/package loop without NSIS:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_windows.ps1 `
  -FastLocalStagedApp `
  -SkipChecks `
  -SkipSmoke
```

This produces a staged `target\release\scriber-desktop.exe` plus sidecars,
records `buildMode.artifactKind=staged-app`, and does not claim installer
validation. A successful staged build also creates the local AutoResearch
runtime attestation beside the executable. Run FastLocal only against that
unchanged staged directory: Doctor and the scorer reject missing manifests,
source changes, or a mismatched desktop, backend, or audio sidecar, even when
the stale component reports the same semantic version.

Collect the complete installed App-UX package before FastLocal through the
checked-in orchestrator, using a fresh empty evidence directory:

```powershell
powershell -NoProfile -File scripts\perf\collect_app_ux.ps1 `
  -Suite FastLocal `
  -InstallRoot Frontend\src-tauri\target\release `
  -OutputDir tmp\app-ux-fastlocal `
  -PythonExecutable build\venv-py315-offline\Scripts\python.exe

powershell -NoProfile -File scripts\perf\run.ps1 `
  -Suite FastLocal `
  -InstallRoot Frontend\src-tauri\target\release `
  -OutputDir benchmarks\results\raw `
  -AppUxEvidencePath tmp\app-ux-fastlocal\app-ux-evidence.json
```

The first command runs the existing collector in `--prepare-only` mode, passes
that exact request to the installed lifecycle collector, and merges its
hash-bound import with the six UI Automation scenarios into one eligible
`b7-app-ux-v1` package. Run ID, installed desktop SHA-256, harness SHA-256,
schema SHA-256, scenario order, and sample counts must agree at every stage.
`run.ps1` accepts only the explicit evidence path for FastLocal or FullLocal;
it clears any inherited `SCRIBER_B7_APP_UX_EVIDENCE` while launching the
endpoint probe so process-global state cannot silently select another package.

AutoResearch B7 canonical visible-text evidence must use the installed app. The endpoint
probe launches one isolated Tauri runtime per provider with a UUID-gated replay
capability, prepares a fixed product-owned fixture, binds `arm` to the focused
TextReceiver PID plus process creation time, and polls status until the normal
Live Mic pipeline completes. Microsoft traverses the real Azure-MAI adapter and
parser through a local one-shot raw transport. Before activation that lane
prepares bounded decode references from the exact PCM fixture; the measured
transport then uses bundled ffmpeg to decode the actual MP3 upload and rejects
corruption, content/duration mismatch, a non-zero or overlong tail, and any
URL/API/model/locale/definition or credential-sentinel drift. Soniox traverses Pipecat 1.14's
real `stt-rt-v5` WebSocket parser through a loopback server. Speechmatics
traverses the real `speechmatics_async` Batch-v2 adapter and JSON-v2 parser;
its local one-shot raw transport fully consumes and validates the uploaded WAV
without network I/O or an API key. Microsoft and Speechmatics replay also
require the adapter transport to attest the actual frozen preparation ID;
requested candidate paths that fall back remain production-safe but fail the
benchmark sample closed. Both FastLocal and
FullLocal use only 5-, 15-, 30-, and 60-second fixtures. Eligible promotion
latency consists of the external-observer-bound
`activation_received_to_final_text_observed` and
`stop_requested_to_final_text_observed` distributions for every
provider-duration series. Fixture bytes/format/duration/phase,
run/sample/session/process generation, target generation, marker source/order,
clipboard/paste callback, and cleanup all fail closed. Each series must have a
zero failure rate and non-regressing p50/p95 against its matching baseline;
legacy provider-final tails are diagnostic only. Source-level `TextInjector`
imports or fabricated provider markers are not valid evidence.

FastLocal requests five samples per provider-duration series; FullLocal requests
30. A report missing any Microsoft, Soniox, or Speechmatics series at 5, 15,
30, or 60 seconds
is incomplete and cannot promote a candidate. These local replay runs validate
the product path and scorer, but they are not evidence of a live cloud-provider
speed gain or of a production Rust codec.

`scripts/perf/run.ps1 -Suite ProviderReplay` is the bounded Issue #18 lane. It
keeps runtime-attestation checks before and after the endpoint probe, runs five
installed samples for every provider at exactly 5, 15, 30, and 60 seconds, and
does not invoke overlay-hotkey or App-UX probes. A scoped successful run may exit
zero with `PROVIDER_REPLAY_MEASURED`, while `promotionEligible` stays false and
`local_wux` stays unknown; it is not a general promotion gate.

The matched candidate check uses explicit switches so `.env` defaults cannot
change either side accidentally:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\perf\run.ps1 `
  -Suite ProviderReplay `
  -InstallRoot Frontend\src-tauri\target\release `
  -OutputDir tmp\issue18-provider-replay-baseline `
  -AzureMaiCaptureTimeMp3 Disabled `
  -SpeechmaticsCaptureTimeWav Disabled

powershell -NoProfile -ExecutionPolicy Bypass -File scripts\perf\run.ps1 `
  -Suite ProviderReplay `
  -InstallRoot Frontend\src-tauri\target\release `
  -OutputDir tmp\issue18-provider-replay-candidate `
  -AzureMaiCaptureTimeMp3 Enabled `
  -SpeechmaticsCaptureTimeWav Enabled
```

The 2026-07-21 final runs each passed 12/12 series and 60/60 exact samples with
zero text, focus, or clipboard errors and drift-free runtime attestations. Both
candidates remain default-off because at least one matching duration regressed
a canonical p50 or p95. Azure still showed a useful diagnostic reduction in
Stop-to-provider p50 for all four durations; that supporting phase cannot
override an externally observed canonical regression.

Default real YouTube smoke URL:

```text
https://www.youtube.com/watch?v=0wEjbSYNUM8
```

The release-facing installed YouTube gate is the separate five-lane
`scriber-installed-youtube-video-matrix-v1` contract. It installs one candidate
once, runs the bundled offline QuickJS/yt-dlp holdouts first, and then runs five
sequential installed lanes against one isolated data root. The pre-vetting
producer is Python and is invoked against a staged or temporary installed
candidate with the project interpreter:

```powershell
New-Item -ItemType Directory -Force tmp\youtube-matrix-prevet-scratch | Out-Null
scripts\project-python.cmd scripts\prevet_installed_youtube_video_matrix.py `
  --fixture scripts\fixtures\installed-youtube-video-matrix-v1.json `
  --candidate-payload <install-root> `
  --runtime <install-root>\backend\tools\ffmpeg\qjs.exe `
  --scratch-root tmp\youtube-matrix-prevet-scratch `
  --output tmp\youtube-matrix-prevet.json
```

```powershell
powershell -NoProfile -File scripts\run_installed_youtube_video_matrix.ps1 `
  -InstallerPath <Scriber_x64-setup.exe> `
  -ReleaseTag <vX.Y.Z> `
  -PreflightEvidencePath tmp\youtube-matrix-prevet.json `
  -EnvFile .env
```

The optional env file is scoped to each child smoke and may supply provider
configuration; its path and values are not evidence. Matrix evidence contains
only installer/data-root/URL hashes, primary-or-replacement selection, expected
duration/execution/extraction lane, its bound observed format or parsed-caption
selection, the exact installed completion event, bounded outcome/timing fields,
and source/child cleanup results. Each child sets `preferCaptions` explicitly,
clears the bounded runtime-log window, and accepts only
`youtube.captions.completed` for captions-first or
`pipeline.transcription.completed` for audio-provider. Summary generation is
disabled for this route matrix and remains covered by the general workflow
gates. A lane retries its
primary URL exactly once only for
`external-availability`, then uses its pre-vetted replacement once. Any other
failure category fails immediately. Five distinct passing URL hashes from the
same installer, tag, and data root are required.

The tracked candidate fixture is
`scripts/fixtures/installed-youtube-video-matrix-v1.json`. All candidates remain
`installedExtractionPreVetted=false` in source: the boolean is documentary and
never promotes a run. Eligibility comes only from a separately produced
preflight artifact bound to the exact frozen backend, QuickJS wrapper/engine,
ffmpeg, runtime manifest, and fixture hash. The frozen probe tries the three
production selectors from `src.youtube_download` in order for audio lanes. For
captions-first it runs the production caption selector, fetches the bounded
selected caption payload, and requires parseable timed cues. Evidence records
only URL hash, duration and an allowlisted format or caption-route summary
(including container, cue count, and text-character count), never title,
caption URL, caption text, or transcript content.
The matrix runner rejects a missing, stale, mismatched, or lane-incompatible
artifact after verifying the installed bytes. Public page metadata alone must
never promote an extraction-lane assumption.

## Smoke Gate Coverage

Installed frontend smoke verifies:

- installed backend starts without dev Python/Node fallback,
- frontend entrypoint is served,
- referenced JS/CSS assets are served,
- Tauri-origin CORS works for `/api/health`,
- tokenized `/api/runtime` works,
- the real WebView reports frontend-ready.

Recording-overlay visual changes also require a native WebView2 pixel check;
browser screenshots alone cannot expose transparent-window compositor
promotion. Build or install the release-mode Tauri app, select the affected
overlay style, capture both the rest and fine-pointer hover states on a
pure-white desktop surface, and inspect them beside the reference at the same
visible pill size. Acceptance requires white screenshot corners, a capsule
whose dark-pixel span narrows continuously at both rounded ends, a shadow that
also narrows and fades below the capsule, the full-pill gradient, and no opaque
rectangular Canvas surface. Preserve the screenshots and combined comparison
in `artifacts/previews/` for visual releases, then repeat the same check against
the exact downloaded public installer before accepting publication.

Installed package smoke also verifies that the bundled
`scriber-audio-sidecar.exe` exists at the installed app root. This is a
packaging gate only; it does not promote Rust audio capture to the default
engine.

For local polishing, installed-package smoke must additionally verify the
bundled `backend\tools\local-polishing\runtime-manifest.json`, every declared
runtime file, the pinned b10158 version, Vulkan availability with CPU fallback,
and absence of GGUF weights before the user explicitly downloads a model.

Rust audio prewarm sidecar smoke verifies the prewarm lifecycle:

- `prewarmStart` returns a `prewarmId`,
- `prewarmStop` is idempotently routed through the sidecar client,
- stop-health reports observed and buffered frame counters,
- no raw native endpoint IDs are required or exposed,
- `--mode synthetic` checks protocol plumbing,
- `--mode wasapi` starts a real passive WASAPI idle capture stream.

It can be run locally after building the sidecar binary. Synthetic mode remains
the default for CI-safe plumbing checks:

```powershell
scripts\project-python.cmd scripts\smoke_rust_audio_prewarm_sidecar.py `
  --mode synthetic `
  --duration-sec 1 `
  --prebuffer-ms 400 `
  --output tmp\rust-audio-prewarm-sidecar-smoke.json
```

Use WASAPI mode on a Windows machine with a real microphone to exercise the
passive idle stream:

```powershell
scripts\project-python.cmd scripts\smoke_rust_audio_prewarm_sidecar.py `
  --mode wasapi `
  --duration-sec 1 `
  --prebuffer-ms 400 `
  --output tmp\rust-audio-prewarm-sidecar-wasapi-smoke.json
```

This lifecycle-only report does not prove active-capture adoption. Use
`--prewarm-before-capture` on the Rust sidecar capture smoke when the evidence
needs to show buffered idle frames flowing into the next capture:

```powershell
scripts\project-python.cmd scripts\smoke_rust_audio_sidecar.py `
  --mode wasapi `
  --duration-sec 1 `
  --prebuffer-ms 400 `
  --prewarm-before-capture `
  --skip-selected-hash `
  --output tmp\rust-audio-sidecar-adopt-wasapi-smoke.json
```

Use the app-level smoke to verify that Python's `RustAudioPrewarmManager`
actually hands the adopted `prewarmId` to `RustPrototypeFrameSource`, that the
sidecar emits prebuffer frames before live frames, and that idle prewarm resumes
after capture:

```powershell
scripts\project-python.cmd scripts\smoke_rust_audio_app_prewarm.py `
  --mode wasapi `
  --duration-sec 1 `
  --prewarm-duration-sec 1 `
  --prebuffer-ms 400 `
  --output tmp\rust-audio-app-prewarm-wasapi-smoke.json
```

The app-level smoke ignores locally configured favorite microphones by default
so release evidence uses the stable Windows default endpoint. In the default
case, Rust requests must keep `devicePreference=default` and omit
`nativeEndpointIdHash`; the WASAPI sidecar must then report
`endpointSelection.mode=default` and `usedDefaultEndpoint=true`. Add
`--honor-favorite-mic` only for a targeted selected-device investigation. These
Rust audio smokes still do not promote Rust audio to the default engine; longer
physical Always-On-Mic matrix evidence and provider-backed transcription smokes
remain required. The release-readiness validator also redaction-gates the Rust
audio sidecar, prewarm sidecar, and app prewarm smoke artifacts: raw
`SWD\MMDEVAPI\...` endpoint IDs and raw `\\.\pipe\scriber-*` pipe names must
not appear in those reports; only hashes or explicit redaction markers are
acceptable release evidence.

For selected/favorite microphone investigations, a valid Rust prewarm artifact
must either show a redacted native endpoint hash for that selected device or
fail closed before capture. It must not silently fall back to
`endpointSelection.mode=default` for a different microphone. When Python/PyCAW
native inventory is empty in the Tauri runtime, `RustAudioPrewarmManager` can
query private shell IPC `audioEndpointInventory` and use that redacted endpoint
inventory for the selected/favorite mapping. Standalone sidecar smokes without
Tauri shell IPC can still fail closed for selected devices; that is safer than
opening the wrong microphone and is not sufficient installed-app evidence.
The 2026-06-11 Insta360 investigation used this rule: standalone sidecar
evidence failed closed without a native hash, then the rebuilt Tauri backend
support bundle proved `prewarm.engine=rust-wasapi`, the selected
`Mikrofon (4- Insta360 Link)` label, a matching redacted native endpoint hash,
and `usedDefaultEndpoint=false`.

Use the recording hot-path benchmark when Rust audio evidence must include the
actual provider path, not only sidecar frame delivery. The strict provider/Rust
flags require a final STT provider transcript and verify that
`/api/runtime/audio-diagnostics` reported an active `rust-wasapi`
`rust-frame-pipe` capture during recording. The same gate rejects reports where
`microphone.rustAudioFallbackCircuit.open` is true, because those runs prove a
fallback cooldown rather than valid Rust capture evidence. When the Rust report
shows `micAlwaysOn=true`, the individual benchmark summary also requires
redacted `rustPrewarmAdoption` evidence before `rust_audio_engine` is marked
`measured`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\measure_hybrid_baseline.ps1 `
  -RecordHotPathSamples `
  -RequireRecordingHotPathProviderTranscript `
  -RequireRecordingHotPathRustAudio `
  -RecordingHotPathSpeechPrompt "Scriber provider-backed Rust audio validation"
```

This gate needs real provider credentials, microphone access, and the Rust
prototype environment, for example `SCRIBER_AUDIO_ENGINE=rust-wasapi` plus
the WASAPI sidecar feature flags used by the current prototype. Add
`-RequireRecordingHotPathTextTarget` with a controlled
`-RecordingHotPathTextTargetFile` when the evidence also needs to prove
end-to-end text insertion into a target window.

The provider-backed Python-vs-Rust comparison runner is now historical or for
pre-promotion builds that still contain Python capture. It was used for the
2026-06-11 aggressive Rust/WASAPI decision: Rust clearly improved median
hotkey-to-mic-ready and hotkey-to-first-audio latency, delivered valid
`rust-frame-pipe` samples, adopted prewarm, reported no dropped frames, and
kept the fallback circuit closed. Current builds use Rust/WASAPI as the only
live-mic capture path, so a `SCRIBER_AUDIO_ENGINE=python` request is not a
product-path selector anymore. Provider-finalize and total stop-to-text latency
remain visible in reports but are network/STT dominated and do not decide local
audio capture ownership.

For old builds or comparison archaeology, the runner still exists:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_recording_hot_path_comparison.ps1 `
  -RustAlwaysOnMic `
  -RecordingHotPathIterations 3 `
  -RecordingHotPathSeconds 3 `
  -RecordingHotPathEnvFile .env `
  -RecordingHotPathDefaultStt soniox `
  -RecordingHotPathSonioxMode realtime `
  -RecordingHotPathSpeechPrompt "Scriber provider-backed Rust audio validation"
```

The runner sets a legacy `SCRIBER_AUDIO_ENGINE=python` request for the first
pass, then runs the Rust/WASAPI pass. Use `-RecordingHotPathEnvFile` plus
explicit provider overrides when the comparison must load credentials and
provider defaults from a local/release `.env`; the runner records only the file
path and provider names, never secret values. It finally calls:

```powershell
scripts\project-python.cmd scripts\validate_recording_hot_path_comparison.py `
  --python-report tmp\hybrid-baseline\python-recording-hot-path-baseline-recording-hot-path-1.json `
  --rust-report tmp\hybrid-baseline\rust-recording-hot-path-baseline-recording-hot-path-1.json `
  --min-samples-per-report 3 `
  --max-audio-owned-p95-regression-ms 50 `
  --output tmp\hybrid-baseline\recording-hot-path-python-rust-comparison.json
```

The comparison validator rejects unredacted input reports before producing
promotion evidence. Raw `SWD\MMDEVAPI\...` endpoint IDs, raw
`\\.\pipe\scriber-*` pipe names, and non-redacted token fields in either the
Python or Rust hot-path report fail the comparison gate. Final hybrid
readiness also requires the resulting comparison artifact to contain a passing
`inputReportRedaction`, `rustAlwaysOnMic`, `rustMidSessionClean`,
`rustFramePipeFlow`, `rustNoDroppedFrames`, `rustActiveCaptureStable`, and
`rustPrewarmAdoption` checks, so stale comparison artifacts created before
those gates cannot be reused for Rust promotion.

The final readiness runner can require that artifact:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RequireRecordingHotPathComparison
```

It can also produce the artifact directly when provider credentials,
microphone access, and the app under test are available:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunRecordingHotPathComparison `
  -RequireRecordingHotPathComparison `
  -RecordingHotPathIterations 3 `
  -RecordingHotPathSeconds 3 `
  -RecordingHotPathEnvFile .env `
  -RecordingHotPathDefaultStt soniox `
  -RecordingHotPathSonioxMode realtime
```

That runner path calls `scripts\run_recording_hot_path_comparison.ps1` with
`-RustAlwaysOnMic`, writes
`recording-hot-path-python-rust-comparison.json` into the hardware input
directory, and then passes it into final readiness validation.

The hybrid release-readiness runner can produce and validate this app-level
report when Rust audio promotion evidence is being assembled:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunRustAudioAppPrewarmSmoke `
  -RequireRustAudioAppPrewarmSmoke
```

Required app-prewarm evidence now includes the Rust prewarm watchdog status
path. The smoke calls `RustAudioPrewarmManager.ensure_healthy()` before capture
adoption and after idle resume; the report must include
`managerPreAdoptionHealth` and, when resume is enabled,
`managerPostResumeHealth`. Final readiness rejects reports where those snapshots
do not prove active `audioPrewarmStatus` responses with redacted prewarm IDs,
non-negative response times, empty health errors, and
`healthRestartCount=0`. It also requires the bounded redacted `recentEvents`
timeline to contain the expected lifecycle markers: `started` before adoption,
and `adopted_for_capture`, `resume_active_capture`, and `started` after idle
resume. Post-resume snapshots must also expose positive
`activeCaptureResumeReadyCount` plus non-negative
`lastActiveCaptureResumeGapMs`, `lastActiveCaptureStopToReadyMs`, and
`maxActiveCaptureStopToReadyMs`. This prevents a cached `prewarmId` from
counting as proof that Always-On-Mic was still holding a live Rust/WASAPI
prewarm session, and prevents a report with a hidden idle-session dropout or an
unmeasured stop-to-prewarm-ready gap from passing as stable promotion evidence
merely because the watchdog recovered before the final snapshot.
The same app-prewarm smoke rejects source-final reports with
`midSessionFailureReason`, `fallbackReason`, non-empty `lastError`, or a
`framePipeReaderEndReason` other than empty, `stopRequested`, or `endOfStream`.
This keeps app-level Always-On-Mic promotion evidence aligned with the
installed live-recording and provider-backed comparison gates: a broken Rust
frame pipe cannot pass merely because adoption counters were positive before
the break.

For the Always-On-Mic handoff regression specifically, evidence should prove
that adopted WASAPI capture does not stop idle prewarm from the parent
`captureStart` handler. The sidecar must transfer the old `PrewarmSession` into
the capture writer, write adopted prebuffer blocks, call `IAudioClient.Start()`
for the replacement stream, and then stop prewarm with reason
`adoptedIntoCapture`. Failure reports should preserve explicit reasons such as
`captureStartFailed` or `captureWriterFinishedBeforePrewarmHandoff`. Physical
or installed-app checks should include the post-idle hotkey case, not only
rapid repeated hotkey presses, because the observed regression appeared after
the app had been idle while `SCRIBER_MIC_ALWAYS_ON=1` was enabled.

The running app also persists recovered idle-prewarm watchdog restarts under
`watchdog.lastWarning` when `healthRestartCount` increases during a watchdog
check. Support bundles should therefore show the last brief Always-On-Mic
dropout/recovery even when the stream was already healthy again before the user
opened the Debug Console or clicked Stop in the recording popup.

For Always-On-Mic promotion evidence, make the app-level smoke a long run and
require the same durations plus repeated stop/resume capture cycles in final
validation:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunRustAudioAppPrewarmSmoke `
  -RequireRustAudioAppPrewarmSmoke `
  -RustAudioAppPrewarmDurationSec 600 `
  -RustAudioAppPrewarmPrewarmDurationSec 1800 `
  -RustAudioAppPrewarmCaptureCycles 2 `
  -MinRustAudioAppPrewarmDurationSec 600 `
  -MinRustAudioAppPrewarmPrewarmDurationSec 1800 `
  -MinRustAudioAppPrewarmCaptureCycles 2
```

Supplying either app-prewarm minimum duration or the minimum capture-cycle count
also makes the app-prewarm smoke artifact required, even without the generic
`-RequireRustAudioAppPrewarmSmoke` flag. `-RequireRustAudioPromotionReadiness`
sets the capture-cycle minimum to `2`, so promotion evidence must prove that
Always-On-Mic resumes after at least two active recording stop events. Final
readiness validates each cycle's pre-adoption and post-resume
`audioPrewarmStatus` snapshots plus their `recentEvents` lifecycle markers, so
a report cannot pass by showing only a final healthy prewarm state after one
failed resume.

The top-level release-readiness runner can also produce and validate the
lifecycle report when explicit lifecycle evidence is wanted:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunRustAudioPrewarmSidecarSmoke `
  -RequireRustAudioPrewarmSidecarSmoke
```

Add `-RustAudioPrewarmSidecarMode wasapi` to make that runner gate use the real
passive WASAPI prewarm worker. The gate remains separate from
`-RequireRustAudioSidecarSmoke`: it does not by itself require Rust/WASAPI
endpoint inventory in the physical microphone matrix because it still does not
prove active-capture adoption.

Installed media-preparation smoke verifies real helper paths against bundled
media tools:

- file upload compression,
- upload audio extraction,
- YouTube post-download normalization,
- Azure MAI MP3 preparation,
- optional duration probing.

The frozen runtime gate also requires exact compatible yt-dlp/EJS versions.
Sidecar preparation builds or verifies the locked QuickJS-ng wrapper bundle,
then copies and executes `qjs.exe` beside its patched `qjs-engine.exe`, license,
and canonical runtime manifest before packaging. The verifier must exercise the
exact argument protocol, engine identity, EJS JSON contract, internal timeout
and child reap, and denial of native modules, file imports, and process launch.
Frozen resolution must not consult `PATH` or the source-only
`SCRIBER_QUICKJS_DEV_WRAPPER_PATH`. It must validate the complete quartet
against the committed application-layer trust root, run the exact bound wrapper
self-test off the aiohttp event loop, and reuse that result across library and
subprocess fallback paths. Heartbeat coverage must fail if a slow or timing-out
self-test stalls the loop. YouTube download unit coverage must reject
malformed containers and audio-free fallback formats before a provider receives
them. Caption coverage must verify manual caption priority over automatic
tracks, original-language preference, markup removal, audio fallback, and the
no-audio/no-provider fast path.

The focused product gate runs all six public YouTube route families through the
candidate's frozen backend. Its cases come from
`scripts/perf/profiles/installer-size/youtube-holdouts.json`:

```powershell
scripts\project-python.cmd scripts\smoke_quickjs_youtube_runtime.py `
  --candidate-payload build\candidate-payload `
  --runtime build\candidate-payload\backend\tools\ffmpeg\qjs.exe `
  --output build\quickjs-youtube-smoke.json
```

It requires a cold sequential probe, exact wrapper/engine/manifest identities,
bounded output and deadlines, process-tree cleanup, and input immutability. Its
evidence is intentionally redacted.

The standard QuickJS runtime builder downloads the exact wrapper recorded in
`packaging/quickjs-youtube-runtime-lock-v1.json` from the dedicated
`release-cache-quickjs-wrapper-v3` prerelease and validates its length and
SHA-256 before staging it. This avoids coupling clean GitHub release builds to
the current Windows SDK/MSVC linker. Use
`scripts/build_quickjs_youtube_runtime.py --rebuild-wrapper` only to diagnose
source reproducibility; it must still match the protected output identity and
is not the normal release path.

Release planning and hybrid PR checks run the real remote-asset gate before
expensive builds:

```powershell
pwsh -NoProfile -File scripts\ci\verify_quickjs_wrapper_cache_asset.ps1 `
  -Repo MyButtermilk/Scriber
```

If the prerelease asset must be restored, take `qjs.exe` only from a previously
attested Scriber payload, verify that its length and SHA-256 match the lock, and
republish it through the allowlisted cache publisher:

```powershell
pwsh -NoProfile -File scripts\ci\publish_quickjs_wrapper_cache_asset.ps1 `
  -Repo MyButtermilk/Scriber `
  -SourcePath <verified-qjs.exe>

pwsh -NoProfile -File scripts\ci\verify_quickjs_wrapper_cache_asset.ps1 `
  -Repo MyButtermilk/Scriber
```

Support bundle smoke verifies:

- token protection,
- redaction of dummy secrets in env/settings/logs,
- required diagnostic ZIP members,
- native device-event diagnostics are present and redacted when the Tauri shell
  IPC is available; on supported Windows runs where native events are not
  disabled, the smoke requires COM initialization, monitor registration, and
  callback liveness evidence,
- Rust audio fallback-circuit diagnostics are present and redacted; when the
  circuit is open, the smoke requires reason and remaining-cooldown evidence,
- Rust Always-On-Mic prewarm diagnostics are covered by the REST contract and
  support-bundle redaction: stop-to-prewarm-ready gap metrics must stay typed,
  while raw `prewarmId` / `prewarm_id` values are rejected or redacted,
- redacted audio/text-injection diagnostics, including the latest sanitized
  Tauri `injectText` attempt when present, and Shell IPC transport failures do
  not leak raw pipe names or session tokens,
- redacted post-processing diagnostics in
  `post-processing-diagnostics.redacted.json`, including status, model,
  duration, size counters, and sanitized errors without raw transcript text or
  processed output,
- support-bundle text redaction removes raw Scriber Shell IPC named-pipe paths
  from env files and logs; the installed support-bundle smoke injects a dummy
  Shell IPC pipe path and fails if any raw `scriber-shell-*` pipe remains,
- support-bundle text redaction removes raw Windows `SWD\MMDEVAPI\...` native
  audio endpoint IDs from logs; the installed smoke injects a dummy endpoint ID
  and fails if the raw endpoint survives,
- restoration of runtime `.env` and `settings.json` after the test.

Other available installed smokes include:

- worker crash recovery,
- occupied default port fallback,
- controlled worker shutdown and supervisor recovery,
- authenticated Tauri-managed graceful shutdown with bounded hard-kill fallback,
- bounded Rust audio sidecar cleanup on backend restart and shell exit,
- external backend attach,
- startup-timeout replacement,
- idle stability,
- live recording stability,
- legacy data migration,
- upgrade data preservation,
- strict silent uninstall,
- hotkey registration and optional dispatch/manual hotkey evidence.

## CI

`.github/workflows/hybrid-pr-checks.yml` is the PR and `main` gate.

The Python hybrid job checks imports and collection with minimal dependencies
and verifies the QuickJS asset. The reusable `python-full-suite.yml` workflow
executes the tests once with the complete dependency set. Frontend
tests are typechecked with their own TypeScript project and executed in
addition to the application typecheck/build. Tauri Rust tests and a
commit-pinned `actionlint` workflow check run independently. It intentionally
does not build the full NSIS installer on every PR.
Node setup uses the repository `.node-version` file so CI stays aligned with
`Frontend/package.json` engines. Keep GitHub-owned actions on current majors
(`checkout`, `setup-python`, `setup-node`, `cache`, and `upload-artifact`) so
the workflows do not fall back to deprecated Node action runtimes. The pinned
actionlint v1.7.12 invocation ignores only its known pre-`concurrency.queue`
schema error; GitHub documents `queue: max`, and every other actionlint check
remains active.

Before creating a version tag, reuse a successful, still-fresh
`.github/workflows/release-qualification.yml` run for the exact current main SHA,
or dispatch it once on `main`. It captures `github.sha` and first looks for a
canonical main CI run with the same SHA and immutable workflow provenance.
Discovery allows three minutes for a delayed main run; pending runs are awaited
within a bounded 20-minute planning window. It reuses all six successful quality gates,
including Windows real-browser File upload. Only missing or unusable source
evidence starts its own six gates; known matching failures block qualification.
The final API contract always checks the selected path. The workflow has read-only
repository permissions and no signing, installer build, or release publication.
A PR's synthetic merge SHA or a different main commit cannot supply this evidence;
ordinary main CI still needs the lightweight qualification record before tagging.

```powershell
# Dispatch only when no matching valid qualification is already available.
gh workflow run release-qualification.yml --repo MyButtermilk/Scriber --ref main
gh run list --repo MyButtermilk/Scriber --workflow release-qualification.yml --limit 5
gh run watch <qualification-run-id> --repo MyButtermilk/Scriber --exit-status
scripts\project-python.cmd -m scripts.ci.pre_tag_qualification create-tag `
  --repo MyButtermilk/Scriber `
  --run-id <qualification-run-id> --run-attempt <qualification-run-attempt> `
  --head-sha <full-qualified-commit-sha> --tag vX.Y.Z `
  --evidence tmp\pre-tag-qualification.json
```

Use the successful run's full `head_sha` and `run_attempt`. The tag helper
checks canonical origin, current main, concrete app version, complete quality
and contract jobs, all earlier attempts, immutable reusable-workflow provenance,
and 24-hour freshness before creating an annotated tag at that exact SHA. It
also requires any fresh matching main CI run to have completed successfully,
so a separate green qualification cannot hide a main failure the release would
reject. Qualification may start while matching main CI is running; tagging waits
for its successful completion. A successful
`Reuse canonical main quality (<run>/<attempt>)` job exposes the pinned main run
and attempt through the GitHub API. The contract and tag helper revalidate that
source and its six jobs rather than trusting a downloaded JSON report. Missing,
ambiguous, failed or changed bindings cannot authorize skipped local gates.
It never force-pushes or replaces tags. If main advances, qualify the new commit
before tagging. Failed attempts cannot be erased with a failed-job rerun.

The release planner requires a successful qualification completed before the
tag workflow's original creation time. It fails closed on unavailable API data,
incomplete pagination, pending/failed/skipped jobs, changed attempts, stale data,
or post-tag qualification. Before signing it rechecks the pinned qualification
run and attempt, its selected main source when reused, jobs, provenance and
freshness. Uploaded JSON is diagnostic
output, never authorization. All existing quality/signing/installer/publication
barriers remain active. Direct `git tag`/`git push` bypasses the safe creation
helper and can still consume a tag; the release rejects such an unqualified tag.
Do not repair it by retargeting an immutable version tag.

`.github/workflows/release-windows.yml` is the Windows release build.

It:

- first selects canonical main quality evidence for the identical source SHA,
  under 24 hours old, with both reusable workflows pinned to that SHA. Missing
  or unavailable provenance runs the complete release suite; a known failed
  matching run blocks release. On a cold double miss, both product producers
  and final-job dependency preparation start immediately after planning. The
  packager accepts each producer's successful build/upload steps and exact
  artifact IDs without waiting for optional dependency-cache export. Before
  assembly/signing, `release_quality_source.py` requires successful Ruff,
  frontend, Rust, pytest, browser integration, and mypy jobs, rechecking the
  selected run/attempt and current release identity. Its
  `release-quality-gates.json` records the accepted source and job identities.
  A skipped or failed cold
  producer preserves the established single-runner fallback, while a failed
  quality gate cannot produce or publish an installer. Python pytest (four
  workers), real-browser integration, and mypy now run in independent jobs;
  retrying a browser job does not repeat an already-passed full suite. Exact
  Python environments and Rust debug compilation state are restored when
  compatible. Different source SHAs still run every check. Only canonical main pushes save
  these caches; environment validation falls back to a fresh install on misses
  or invalid Python inventories,
- never cancels an in-progress `v*` tag release because a second run starts;
  diagnostic branch dispatches remain cancelable. The complete Windows
  build/sign/publish job for every `v*` tag shares one `queue: max` concurrency
  lane, and GitHub publication uses `make_latest: legacy` so a slower older tag
  cannot replace a higher semantic version as the updater's latest release,
- pins every third-party action in the CI/release graph to a reviewed full
  commit SHA; adjacent comments retain the human-readable upstream version,
- sets up Python, Node, Rust, and MSYS2/UCRT64,
- runs automatically only on `v*` tags as the signed updater release path;
  `workflow_dispatch` remains available for explicit diagnostics and cache
  maintenance. Ordinary `main` pushes do not build a second installer,
- runs the tag-only signing preflight immediately after checkout and Outlook
  validation, before computing or restoring any release cache. It rejects
  missing updater keys without an official-release escape hatch, rejects
  non-HTTPS updater endpoints, verifies a configured private-key path exists,
  and rejects Authenticode timestamp/publisher settings that would be silently
  ignored because Authenticode verification is disabled. The preflight logs
  only configuration state and never key material, passwords, or paths,
- computes normalized release cache key files before dependency setup so
  version-only changes in `package-lock.json` and `src/version.py` do not
  invalidate dependency caches that do not actually depend on the app version.
  Cargo metadata is kept stable, and the release-only Tauri version is injected
  through a generated config overlay. The standalone audio worker has its own
  package version and PE resources, so app-version changes also preserve its
  exact finished-product cache. Its own source/dependency/toolchain changes
  still invalidate the worker, and the installed basename remains unchanged,
- uses one canonical key-file identity across the planner and Windows jobs.
  The planner probes finished products through the same direct single-file
  `hashFiles('build/cache-keys/<name>.txt')` expressions used by the Windows
  cache and release-asset steps. The raw SHA-256 outputs from
  `scripts\ci\finalize_release_cache_keys.ps1` remain separate cross-runner
  parity evidence; every producer and the final job rematerialize the files,
  and cold-product parity validation rejects any mismatch before reuse,
- reports entry counts and short SHA-256 fingerprints for each normalized cache
  key file in the GitHub Step Summary. Compare these fingerprints between runs
  before assuming a cache miss means unnecessary dependency rebuilding,
- restores heavyweight caches with `actions/cache/restore` and saves the large
  tag-scoped Cargo, `.venv`, and wheelhouse trees only on an explicit cache
  refresh. A successful tag does promote a missing exact frozen backend,
  Profile B FFmpeg, or focused Rust sidecar snapshot to its internal cache
  release so sibling tags do not repeat the same unchanged build,
- hands newly populated Rust/frontend dependency caches from cold producers
  to a detached main-branch maintenance job after publication. The passive
  archive is hash/inventory checked, and the original successful tag run,
  public release, main ancestry, source SHA and recomputed keys must match
  before it can seed caches visible to future tags. Full environment/durable
  snapshot refreshes still require explicit maintenance. Manual
  feature-branch diagnostics cannot replace shared caches. A normal release still compiles, packages,
  signs, verifies, and publishes exactly one installer in one tag-triggered
  workflow run,
- refreshes `scriber_shell_core-*` compiler sessions independently of the
  Cargo dependency cache. Both desktop build paths clear old sessions before
  restoring the separate layer. The fallback skips that download if the
  attested binary pair is usable. A prefix hit must match the pinned toolchain
  and dependency hash. Cargo checks the inputs again. Only an exact match
  on the additional Rust source key suppresses exporting a new session.
  The producer uploads any new state after binary handoff. Maintenance checks
  the original release, both keys and the bounded archive before saving on
  `main`. Cleanup waits for both publishers and rechecks the latest release,
- publishes and verifies the signed app/updater before bounded cache
  maintenance. Missing FFmpeg, backend, audio, and diarization cache products
  are then uploaded concurrently by
  `scripts\ci\publish_finished_component_caches_parallel.ps1`; each child has
  a private `GITHUB_OUTPUT`, and failures remain visible warnings without
  delaying or invalidating the verified app release,
- overlaps frontend type checking, sidecar preparation, and the Tauri
  `--no-bundle` compile. The compile uses a generated config overlay with
  `bundle.resources: []` and `bundle.externalBin: []`; after the join, `tauri bundle` uses the original full
  generated config and therefore revalidates and packages the staged backend,
- restores release caches for Python `.venv`, Python wheels, frontend
  `node_modules`, Rust/Tauri, backend sidecars, and Profile B media tools. The
  explicitly keyed npm package store is restored only after an exact
  `node_modules` miss, so the hot path avoids an otherwise redundant archive
  download while a cold install can still reuse downloaded packages. Its key
  uses normalized `build\cache-keys\frontend-dependencies.txt`, so version-only
  lockfile churn does not change that fallback. On an exact `node_modules`
  cache hit, the workflow checks npm install metadata only; `npm run check`
  remains the real frontend correctness gate inside
  `scripts\build_windows.ps1`,
- retains exactly one `node-cache-Windows-x64-npm-*` package-store generation
  on `main` for the two setup-node-backed Quality Gates instead of classifying
  that active cache family as obsolete. Completed tag and feature-ref copies
  remain eligible for removal because GitHub cannot use them to warm sibling
  releases. This preserves package downloads only: each Quality Gate still
  runs its exact `npm ci` and its full typecheck, lint, test, build, Clippy, or
  Rust-test contract,
- restores the exact complete-sidecar cache first, then the stable frozen
  runtime cache, before Python `.venv` and wheelhouse restore. An exact complete
  sidecar hit needs neither the runtime cache nor the dependency environment. A
  runtime hit stages the tracked, concrete-version `backend\app` layer without
  rerunning PyInstaller. Only a miss in both finished products restores or
  constructs the dependency environment. The workflow fingerprint and the
  builder's internal runtime key are separate identities and both must validate;
  never attach a missing workflow fingerprint while restoring an older cache,
- restores Python `.venv` from the internal `release-cache-python-venv-v1`
  artifact when the ref-scoped Actions cache is cold, so unchanged Python
  requirements can skip pip installation entirely after `pip check`,
- restores and validates the existing complete main quality environment early
  for final installer smoke. With an attested backend/runtime and no explicit
  refresh, it supplies the smoke interpreter directly and avoids a second pip
  install. Inventory, `pip check`, and real smoke imports must pass; invalid
  environments use the established full install path. No reduced dependency
  list substitutes for the real File/YouTube/provider import closure,
- makes an explicit
  `main`-branch `refresh_release_cache_artifacts=true` run enter the Python
  restore/validation path even when the exact backend is already reusable. The
  refresh requires the exact CPython-versioned virtualenv and wheelhouse,
  verifies the wheelhouse with an offline resolution of both release
  requirement sets, republishes both durable snapshots, and fails if either
  publisher does not report success. A restored wheelhouse also seeds the exact
  main Actions cache instead of being discarded after the maintenance run,
- restores and validates that exact Python environment for every official
  release even when an exact backend product or frozen runtime was reused. The
  downloaded-installer media smoke imports the tracked source harness and
  therefore receives the validated `.venv` interpreter explicitly. Wheelhouse
  recovery and pip installation run only when the exact virtualenv is missing
  or invalid; this smoke requirement must not trigger a backend rebuild,
- restores an explicitly keyed pip download/build store from
  `requirements-base.txt` and `requirements-build.txt` only as a final fallback
  when the prebuilt backend sidecar and both wheelhouse/venv layers miss;
  `actions/setup-python` does not eagerly restore that store on the hot path,
- keeps GitHub-owned `actions/cache/restore` steps sequential within one job,
  but downloads the independent Rust-audio, Rust-diarization, and Profile B
  FFmpeg internal-artifact fallbacks concurrently after their Actions-cache
  results are known. The helper uses fixed disjoint destinations and private
  child output files; overlapping Rust/main-target, backend, `.venv`, and
  wheelhouse restores remain serialized,
- makes the cold backend producer restore the same dependency/toolchain-keyed
  Cargo registry, fingerprints, build outputs, dependencies, and incremental
  state as the cold Tauri producer, then runs
  `scripts\ci\prune_rust_dependency_cache.ps1` before building. A
  worker-input Rust audio miss must use that restored shared
  `Frontend\src-tauri\target` instead of a cold isolated target. The standalone
  diarization worker may still be prepared in parallel because it has a
  separate target and disjoint output,
- can import the newest internal Rust/Tauri cache artifact only when Actions
  restore reports no matched key. A partial `cache-matched-key` is retained as
  incremental state instead of downloading and expanding another 1.6 GB,
- stores Cargo dependency state under a toolchain/Cargo-metadata key that does
  not change for ordinary app source or UI edits. A separate exact Tauri app
  bundle-binary cache contains `scriber-desktop.exe` and the required
  `minisign-verify.exe`; both are version-, length-, and SHA-256-attested. It is
  keyed by the complete app inputs, concrete version, commit, toolchain,
  target/profile, updater-runtime fingerprint, and its export/import scripts. A
  validated hit uses `tauri bundle`. An incomplete or older manifest fails
  closed before packaging. On a miss, the compile-only overlay allows `tauri build
  --no-bundle` to overlap the sidecar producer; the same full-config `tauri
  bundle` path runs only after both complete,
- prunes `build\tauri-sidecar-cache` to the one metadata-attested internal key
  before Actions save or durable publication, preventing cache generations
  from recursively accumulating older complete PyInstaller sidecars. The
  entry directory is a 24-hex SHA-256 prefix for Windows PowerShell 5.1 path
  safety; selection, cold-product transfer, and validation continue to bind it
  to the complete 64-hex key stored in the manifest,
- reports exact Actions hits, ambiguous Actions `restore-key-or-miss` outputs,
  release-artifact fallbacks, and cheap path evidence separately. In GitHub
  cache terminology, `cache-hit=false` can mean a restore-key hit or a true
  miss. The same evidence is uploaded as `release-cache-summary.json`; use it
  with the effective source and path evidence in the summary before concluding
  that unchanged packages were downloaded or rebuilt,
- downloads from a finished GH run can be reduced to an Oracle/AutoResearch
  input with
  `python scripts\summarize_release_artifacts.py tmp\installer-speed-runs\<run-id> --output tmp\installer-speed-runs\<run-id>\release-artifact-summary.json`.
  Current release workflow runs already generate `release-artifact-summary.json`
  before uploading `scriber-windows-release`, so this command is mainly for
  regenerating the summary after local artifact inspection.
  The summary combines `release-metadata\build-timing.json` and
  `release-cache-summary.json` so speed reviews start from measured phases and
  cache evidence instead of raw-log screenshots. It also reads backend sidecar
  metadata from `build-timing.json`, including the internal PyInstaller sidecar
  cache hit, Rust audio sidecar cache hit, and nested sidecar phases. Rust cache
  evidence includes a combined `Rust build` row for automated correlation plus
  split Cargo/target rows for manual diagnosis. The summary emits diagnostic
  codes for common timing causes, including `pyinstaller-rebuilt`,
  `rust-audio-rebuilt`, `backend-sidecar-cache-not-hot`,
  `effective-cache-miss`, `ambiguous-actions-restore`, and
  `tauri-bundle-dominant`. It also emits recommendation codes such as
  `inspect-backend-sidecar-cache`, `inspect-rust-audio-cache`,
  `inspect-effective-cache-misses`, `inspect-path-evidence`, and
  `profile-tauri-bundle`,
- captures the Tauri bundle console output as
  `release-metadata\tauri-windows-bundle.log` and writes
  `tauri-bundle-log-summary.json` with counts for Cargo index updates, crate
  downloads, Cargo compile lines, NSIS, updater/signing lines, and the first
  compile lines. ANSI color sequences are stripped before matching so colored
  Cargo output from GitHub logs is counted reliably. Each captured line is
  timestamped, so the same summary also reports first-output-to-`makensis`,
  `makensis`-to-updater-signature, and first-output-to-last-output durations.
  The capture path runs `npm run tauri:build -- --no-bundle` followed by
  `npm run tauri:bundle`, or only the latter for an exact attested app binary,
  through
  `cmd.exe /d /s /c "... 2>&1"` because Tauri/Node can write normal
  informational lines to stderr. Those lines are not release failures unless
  the native exit code is non-zero, and PowerShell must not surface them as
  `NativeCommandError`.
  The release artifact summary reads
  this file and can emit `tauri-crate-downloads-detected`,
  `tauri-cargo-compile-detected`, `tauri-bundle-no-cargo-rebuild-detected`, or
  `tauri-nsis-signing-heavy`, plus recommendations such as
  `inspect-tauri-cargo-fingerprints`, `measure-nsis-signing`, or
  `profile-nsis-compression-signing`,
- includes the version-stable `tauri.conf.json`, Tauri capabilities, and app
  icons in the exact Tauri app-binary key. The large Cargo dependency key is
  intentionally limited to dependency/toolchain inputs,
- reads the public Entra application ID from the
  `SCRIBER_OUTLOOK_CLIENT_ID` GitHub repository variable. Official `v*` tag
  builds fail before dependency setup unless it is a canonical non-nil GUID.
  The Tauri binary embeds that value and forwards it to the backend worker;
  the exact app-binary cache key records only a presence flag and SHA-256 so a
  configuration change cannot restore an older unconfigured binary and the raw
  identifier does not enter cache metadata,
- keeps only the expensive frozen Python runtime version-neutral. The physical
  application layer and complete-sidecar key contain the concrete
  `src/version.py` bytes and version manifest. The Rust supervisor still injects
  `SCRIBER_VERSION`, and `tests/test_version_contract.py` protects installed
  version reporting, but application/version changes must never be normalized
  out of the application or complete-sidecar identity. The exact Tauri app also
  carries the concrete app version and must miss on a version-only release;
  Cargo dependency/incremental layers and both standalone audio and diarization
  workers remain reusable,
- enables `CARGO_INCREMENTAL=1` for the main Tauri release binary and caches
  `Frontend\src-tauri\target\release\incremental` in both the Actions cache and
  the internal Rust release artifact. This gives version-bump and small
  Rust-shell edits a warmer rebuild path while preserving normal release
  validation,
- builds the Tauri shell library as `rlib` only for the Windows desktop
  release path. The `staticlib` and `cdylib` crate types are kept out of this
  Windows-first package because Tauri documents them for mobile targets and
  they produced extra library artifacts that do not participate in the NSIS
  updater installer,
- accepts optional `SCRIBER_CARGO_LOG` as a GitHub repository variable. Set it
  to `cargo::core::compiler::fingerprint=info` for a diagnostic run when Cargo
  recompiles unexpectedly, then unset it after the fingerprint reason is known,
- restores Profile B from a reusable GitHub release artifact when the
  per-ref Actions cache is cold, validates restored Profile B media tools before
  reuse, and builds FFmpeg Profile B only when neither restored source passes
  validation,
- appends the `Build Windows installer` phase timings from
  `release-metadata\build-timing.json` to the GitHub Step Summary, so residual
  build time can be attributed before changing dependency caches,
- collects only release artifacts listed in `release-metadata\latest.json`. If
  a listed artifact has a non-empty updater signature in `latest.json`, the
  sibling `<artifact>.sig` file is required and the workflow fails before upload
  if it is missing,
- keeps non-tag cache/warmup artifact uploads metadata-only by default. The
  installer is still built and validated, but the large `.exe` and `.sig` are
  copied to `release-artifacts` only for signed `v*` tags or when
  `SCRIBER_UPLOAD_FULL_NON_TAG_INSTALLER=1` is set for a deliberate non-tag
  installer download,
- passes the produced media tools to `scripts/build_windows.ps1`,
- skips the full Python unit suite in the packaging step; run it before release
  or through PR/readiness gates. The release workflow therefore installs
  `requirements-base.txt` and `requirements-build.txt`, but not
  `requirements-dev.txt`,
- runs media-preparation and runtime dependency footprint gates,
- uploads or publishes NSIS artifacts and release metadata; GitHub Actions
  artifact upload uses `compression-level: 0` because the installer is already
  compressed and double-compressing it burns runner time with little or no size
  benefit,
- optionally validates Authenticode signatures and Tauri updater metadata when
  signing/updater secrets are configured.

Normal tag releases restore internal release-cache artifacts and never repack
the large Python `.venv`, wheelhouse, or Rust target automatically. When a
bounded exact backend, audio/diarization sidecar, or Profile B asset was missing
and had to be rebuilt, the successful tag publishes that one attested product
for later sibling tags; unchanged exact assets are not uploaded again on that
tag path. A manual `main` run with
`refresh_release_cache_artifacts=true` deliberately republishes all four
bounded products so missing or empty durable cache releases are repaired. The
same explicit run also materializes, validates, publishes, and saves the exact
CPython `.venv` and wheelhouse independently of backend reuse; routine tags and
non-refresh diagnostics remain restore-only. Python publication is a required
maintenance postcondition rather than a best-effort side effect. The final GC
keeps exactly one Actions-cache generation per allowlisted family,
removes superseded internal cache-release tags, and retains only the globally
newest asset inside each current cache release. Start that maintenance run only
after the intended change is on `main`:

The durable cache publisher uses Windows' native bsdtar ZIP writer with standard
Deflate. It archives from inside the source directory so dotfiles and
Windows-hidden files survive, then fails before upload unless the native command
succeeds and the resulting ZIP has exact relative-path, file-count, and
uncompressed-length parity with the source inventory. The `.zip` asset names and
`Expand-Archive` restore contract are unchanged. Keep the focused Windows
round-trip regression in `tests/test_windows_authenticode_gate.py` when changing
this transport.

```powershell
gh workflow run release-windows.yml --repo MyButtermilk/Scriber --ref main -f refresh_release_cache_artifacts=true
```

The refresh first saves any missing exact Actions caches, then applies the
allowlisted GC. A final non-best-effort inventory pass requires the computed
`scriber-rust-dependencies-v1-Windows-<sha256>` key to be the sole Rust
dependency generation on `refs/heads/main` and fails if any Actions-cache,
internal cache-release tag, or superseded cache-release asset still qualifies
for deletion. This final verification is the authority for a clean cache
maintenance run; do not infer success only from the earlier cache-save step.

Only the separately frozen Python runtime cache is version-neutral for
`src/version.py`; it contains no `src` application code. The application layer
and full backend sidecar carry the concrete version and exact file inventory.
The standalone Rust audio sidecar has an independent worker version in its PE
metadata and manifest. App-version changes preserve its exact product, just as
they preserve the separately built diarization worker. Both still rebuild when
their own source, dependency, resource, or toolchain inputs change.
The Tauri supervisor still passes the installed app version through
`SCRIBER_VERSION`, and `src.version.app_version()` reads that environment
override, but this runtime contract is not permission to normalize the concrete
version out of application/full-sidecar keys.
The Rust shell uses Tauri package metadata for that value, not
`CARGO_PKG_VERSION`, because Cargo package metadata is deliberately stable for
cache reuse. Its internal and GitHub-level cache keys share
`packaging\backend-sidecar-output-contract.json` rather than hashing
`scripts\build_tauri_backend_sidecar.ps1`. Bump the contract revision when
sidecar-builder behavior changes output without changing the hashed
source/spec/requirements/media-tool/flag inputs; do not bump it for diagnostic,
timing, or parallel orchestration edits.

To diagnose a complete-sidecar miss after successful cold product imports,
run `scripts/build_tauri_backend_sidecar.ps1` with `-NoProfile -File` under
both `pwsh` and `powershell.exe`. Pass `-InspectSidecarKeyForRuntime` with
the recorded inner `inputManifest.runtimeCacheKey` from `cache-manifest.json`,
the same media flags and an explicit `-MediaToolsDir`. This read-only comparison
returns the application and full sidecar keys without provisioning Python or
staging files. Confirm actual reuse in `build-timing.json` via
`sidecar.cache.hit` or `sidecar.targetCurrent`. Normal builds always verify
the pinned interpreter and compute the runtime key from source.

On 2026-12-17, a local Windows comparison using the 0.5.167 sources, official
CPython 3.14.9 and the same validated frozen runtime measured 38.693 s for the
original packaging step (runtime hit, complete sidecar miss) and 17.857 s for
the corrected step (complete sidecar hit). The PowerShell 7 producer ran
separately. Each Windows PowerShell 5.1 run used a fresh output directory and
included frozen import and application validation. Of 567 output files, 565
were byte-identical across those two runs. Only build metadata and the FFmpeg
profile's timestamp and paths differed. A second restore with only the complete
sidecar cache available also hit (19.127 s). These timings cover backend
preparation only, excluding Tauri staging, signing and publication.

For build-time triage, use the GitHub Step Summary and
`release-metadata\build-timing.json` before removing checks. The v0.4.15 GitHub
release build showed that media-preparation smoke and runtime dependency
footprint were about 1.4 seconds and 0.25 seconds respectively, while backend
PyInstaller and Tauri/NSIS dominated the build. Keep the cheap release evidence
gates unless they become a measured bottleneck.

`scripts\ci\write_release_cache_keys.ps1` writes the normalized key inputs used
by the release workflow. Keep this normalization in place when changing release
version files; otherwise patch-only version bumps will cause avoidable cache
misses for frontend dependencies, Rust build outputs, and backend sidecar
scratch caches.

The reusable FFmpeg Profile B artifact is published to the internal prerelease
tag `ffmpeg-profile-b-n7.0-v4` as
`scriber-ffmpeg-profile-b-n7.0-v4-Windows.zip`. That asset is not an app
release. It is only a fallback source for future release builds when GitHub
Actions cache scope isolation prevents a new tag from seeing a previously saved
cache. Every restored copy is still validated with the Profile B manifest and
media-preparation smoke before it can be bundled. Refresh it only through the
manual release-cache refresh workflow path after real Profile B input changes.
The versioned tag and locked ZIP are immutable: a valid existing asset is
reused without repacking or upload, and any byte mismatch fails closed. A real
Profile B payload change requires a new `vN` cache tag and a new reviewed lock;
global cache refreshes must never clobber the current locked generation.
The v4 gate explicitly requires the WAV muxer and proves WebM/Opus to mono
16 kHz PCM WAV conversion for local ASR and speaker separation; an older v3
binary must be rejected rather than silently reused.

## Signing And Updater Status

Tauri updater plugin wiring exists in the shell, frontend settings UI, and the
startup path for installed builds. The frontend owns automatic checks. It waits
briefly after startup, checks the configured updater endpoint in the background
about once per week, caches the latest result locally, and suppresses update
notifications while recording or transcription is active. Settings exposes
manual check, install/restart, release notes, one-day deferral, per-version
skip, and an automatic-check toggle. The tray panel also surfaces actionable
updates with a prominent install-and-restart button, while the Windows tray icon
switches to a blue download badge for available updates and a recording badge
while capture is active.

Exercise both installation entry points on Windows. The Settings test
`DesktopUpdateConnection.test.tsx` includes the live socket and health timer.
Unchanged credentials after focus and two polls must allow the handoff.
Changing the endpoint or token must prevent it. The native tray tests run
the actual updater plugin against a version-signed four-byte loopback fixture,
a modified copy and an incorrect advertised version. The test restores
metadata locally, which requires a version inside the signed comment.
An assertion stands in for the installer. The tests also cover
concurrent owners, an active meeting, a short capture between idle reads and
retry after a failure. The MSVC shell-core test executable links Tauri's
native menu code and needs its own Common Controls v6 manifest. Its build
script embeds that dependency because the desktop package's resource step
does not run for the separate test executable. Without it Windows can return
`STATUS_ENTRYPOINT_NOT_FOUND` before the first test.

A real Windows upgrade is a separate acceptance check.
Start from an older installed build, use **Install and restart** from Settings
or the native tray with the main window closed, and verify the restarted
executable, registration, backend and preserved profile. A check on an
already-current installation only verifies discovery.

The Python backend must not run an updater cron or ping. Update publication is
validated at release time through signed Tauri metadata.

The GitHub release workflow always uses Tauri's free updater artifact signing
with these repository secrets/variables:

- `SCRIBER_TAURI_UPDATER_PUBLIC_KEY`
- `TAURI_SIGNING_PRIVATE_KEY`
- `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`
- `SCRIBER_TAURI_UPDATER_ENDPOINT`

Authenticode additionally uses these values only when explicitly enabled:

- `SCRIBER_WINDOWS_CERTIFICATE_BASE64`
- `SCRIBER_WINDOWS_CERTIFICATE_PASSWORD`
- `SCRIBER_AUTHENTICODE_TIMESTAMP_URL`
- `SCRIBER_AUTHENTICODE_PUBLISHER`
- `SCRIBER_REQUIRE_AUTHENTICODE_SIGNATURE=1`
- `SCRIBER_REQUIRE_AUTHENTICODE_TIMESTAMP=1`

`scripts\prepare_tauri_updater_config.py` prepares the generated release Tauri
config overlay: it writes only the concrete app version, release-only
`beforeBundleCommand = null`, optional NSIS compression, updater artifacts, the
public key/endpoints, and Windows updater quiet install mode. It should write
to `build\tauri-release-config\...` for release builds instead of mutating or
copying the checked-in `tauri.conf.json`. An empty
`SCRIBER_TAURI_UPDATER_ENDPOINT` falls back to the standard GitHub
`latest.json` endpoint. For local signed builds, `scripts\build_windows.ps1` also accepts
`TAURI_SIGNING_PRIVATE_KEY_PATH` and normalizes it to
`TAURI_SIGNING_PRIVATE_KEY` before invoking the Tauri CLI.
`v*` tag release jobs always fail when updater signing is missing. Authenticode
is an additional opt-in controlled by
`SCRIBER_REQUIRE_AUTHENTICODE_SIGNATURE=1`. When enabled, the Windows job
imports the base64 PFX into its ephemeral CurrentUser certificate store without
printing certificate material or passwords, exposes only its public thumbprint,
and configures Tauri with SHA-256 plus the required HTTPS RFC 3161 timestamp
service. Tauri signs the desktop executable, NSIS installer, and uninstaller.
The PyInstaller backend is signed before its runtime hash inventory is written,
so its existing fail-closed layer verification remains authoritative. The
certificate thumbprint and timestamp URL are part of the backend runtime cache
identity; an unsigned cache entry cannot satisfy a signed build.
That decision is validated by
`scripts\ci\validate_tag_release_preflight.ps1` before cache restores or tool
setup. The same preflight validates the effective default/custom updater URL as
an absolute HTTPS endpoint and checks conditional Authenticode policy values;
the later generated-config/build validation remains the local-build safety net.
`scripts\create_release_metadata.py` prefers artifacts whose filename contains
the current app version when auto-discovering release files, and
`scripts\build_windows.ps1` applies the same current-version filter before
writing release metadata. This keeps stale installers left in the bundle tree
out of `latest.json`.

Publishing an update still requires uploading the installer, `.sig`,
`latest.json`, and `SHA256SUMS.txt` to a public HTTPS GitHub Release endpoint,
then running publication verification against the released `latest.json`.
The official workflow creates or reuses a draft only after re-reading the live
annotated tag and `main`. Existing drafts are discovered through a bounded,
authenticated release-list traversal, bound to their numeric GitHub release
ID, and never mutated if they are already published. A missing release is first
created as an empty draft with `generate_release_notes=true`. For both a new
and an existing draft, the workflow first calls GitHub's bounded
`releases/generate-notes` API and requires HTTP 200 for the exact tag and event
SHA. The bound draft must then have exactly `Scriber X.Y.Z` as its title, the
event SHA as `target_commitish`, and the freshly generated body. A rerun refuses
foreign or manually edited metadata instead of patching or adopting it.
Evidence records only the release title, target SHA, bounded UTF-8 body byte
length, and body SHA-256; it never records the release-note body. Existing
assets are deleted by asset ID and replacements are uploaded only through the
bound release's numeric-ID `upload_url`; an exact ID, tag, draft, and metadata
read is the final API operation before every mutation. The uploaded draft is
verified by exact release metadata and release ID plus asset ID, name, byte
size, GitHub SHA-256, and a bounded download hash.

The final draft-byte and expected-state metadata check, live-ref check,
numeric-ID publication PATCH, and published postconditions run in one Python
transaction helper. Title, target SHA, and body length/SHA-256 are rechecked
immediately before and after the PATCH and again during the published-state
download verification. If any post-publication condition fails, including a
body race, that helper returns the same release ID to a verified draft. If the
draft rollback cannot be verified, it deletes exactly that release ID and
requires a confirming HTTP 404. It never resolves a different release by tag
for rollback or deletion.

Authenticode production signing is wired for an imported RSA code-signing PFX
but remains disabled until the certificate is provisioned and the opt-in
repository variables above are configured. `scripts\sign_windows_binary.ps1` uses
SignTool with SHA-256 and an HTTPS RFC 3161 timestamp, then revalidates the
signature, exact certificate thumbprint, and timestamp. The final build report
validates both `scriber-desktop.exe` and `backend\scriber-backend.exe` in
addition to the distributable installer artifacts.

Unsigned local builds are valid for development and smoke testing, but they do
not satisfy final external release-readiness.

The release-readiness runner can invoke the Windows release build before
validating final evidence:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunReleaseBuild `
  -ReleaseBuildEnableTauriUpdater `
  -ReleaseBuildRequireUpdaterSignatures `
  -ReleaseBuildRequireAuthenticodeSignature `
  -ReleaseBuildUseProfileBFfmpeg `
  -ReleaseBuildValidateSlimMediaTools `
  -ReleaseBuildRunMediaPreparationSmoke `
  -ReleaseBuildRunRuntimeDependencyFootprint
```

This calls `scripts\build_windows.ps1` and can produce signed updater metadata,
release metadata, media-preparation evidence, runtime-footprint evidence, and
the build's Authenticode validation report when the required secrets and
certificate/cloud-signing step are available. It still does not create signing
credentials or publish `latest.json`; publication verification remains a
separate gate.

## Release Readiness

Use the top-level release-readiness runner for final external evidence:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 -PlanOnly
```

For a historical promotion build with Python capture, inspect the aggregate gate with:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RequireRustAudioPromotionReadiness `
  -PlanOnly
```

`-RequireRustAudioPromotionReadiness` turns on the full Rust-audio evidence
bundle, including the historical Python-versus-Rust comparison, without starting
long hardware tests by itself. It requires the Rust
WASAPI sidecar smoke, app-level Always-On-Mic prewarm smoke, installed
live-recording smoke, provider-backed hot-path evidence,
Rust/WASAPI endpoint inventory in the physical microphone matrix, and native
device-refresh evidence. It also raises the promotion minima to a 10-minute
Rust sidecar smoke, 10-minute active app prewarm capture, 30-minute idle prewarm
window, and 10-minute installed live-recording smoke. For the installed
live-recording gate it also requires sampled `rust-wasapi` /
`rust-frame-pipe` audio diagnostics with a closed Rust fallback circuit. The
app-level prewarm gate requires at least two stop/resume capture cycles. The
provider-backed comparison artifact is useful only for old/pre-promotion builds
that still contain Python capture; current release evidence should focus on
Rust-only live-recording, prewarm, provider, endpoint, and device-refresh
reports. Add the matching `-Run...` or `-UseExisting...` flags when producing
or reusing reports.

For physical Rust audio hardening, add the sidecar smoke, Rust endpoint
inventory evidence, and native DeviceMonitor refresh evidence as hard gates:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunRustAudioSidecarSmoke `
  -RequireRustAudioSidecarSmoke `
  -RustAudioSidecarDurationSec 600
```

`-RequireRustAudioSidecarSmoke` and `-RequireRustAudioAppPrewarmSmoke`
automatically make the physical microphone matrix require
`--require-rust-endpoint-inventory` and `--require-device-refresh-evidence`.
Device-refresh evidence must show positive native Tauri refresh-hint and
native-hint PortAudio-refresh deltas, so legacy Python/native monitor events
alone cannot satisfy Rust-native device-event evidence.

Add sidecar-local prewarm adoption evidence to that physical smoke when testing
Rust prewarm parity:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunRustAudioSidecarSmoke `
  -RequireRustAudioSidecarSmoke `
  -RustAudioSidecarDurationSec 600 `
  -RustAudioSidecarPrewarmBeforeCapture
```

`-RequireRustAudioSidecarSmoke` validates the generated
`rust-audio-sidecar-smoke.json` in `validate_hybrid_release_readiness.py`. The
report must come from real WASAPI capture, include default-device and selected
native-endpoint-hash runs, read frames without sequence gaps, and preserve
sidecar stop-health metrics. When `-RustAudioSidecarPrewarmBeforeCapture` is
set, the validator also requires positive adopted prewarm blocks in the default
capture, and the runner passes
`--require-rust-audio-sidecar-prewarm-adoption` so reused sidecar reports cannot
silently skip that evidence. Supplying `-RustAudioSidecarPrewarmBeforeCapture`
also makes the sidecar smoke artifact required, even without the generic
`-RequireRustAudioSidecarSmoke` flag. `-RequireRustAudioSidecarSmoke` also makes the
microphone hardware matrix validator require redacted Rust/WASAPI endpoint
inventory evidence for every physical device scenario. Without that flag the
Rust smoke remains visible in the runner plan but optional unless required by
the release evidence target.

The prewarm sidecar smoke can be added independently with
`-RunRustAudioPrewarmSidecarSmoke` and
`-RequireRustAudioPrewarmSidecarSmoke`. This validates
`rust-audio-prewarm-sidecar-smoke.json` for prewarm start/stop routing,
matching `prewarmId`, positive observed and buffered counters, and clean stop
health. `-RustAudioPrewarmSidecarMode wasapi` makes it use the real passive
WASAPI idle stream. It is useful lifecycle evidence, but it is not enough for
default Rust audio promotion without the sidecar capture adoption smoke,
app-wide Always-On-Mic lifecycle integration, and provider-backed transcription
smokes.

For installed live-mic start/stop stability evidence, require:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RequireInstalledLiveRecordingSmoke `
  -MinInstalledLiveRecordingDurationSec 600
```

This validates an existing `installed-live-recording-smoke.json` produced by
`scripts\build_windows.ps1 -RunInstallerLiveRecordingSmoke`,
`scripts\smoke_windows_installer.ps1 -LiveRecordingDurationSec`, or
`scripts\smoke_tauri_desktop.ps1 -LiveRecordingDurationSec` over an installed
app. Supplying `-MinInstalledLiveRecordingDurationSec` or
`-RequireInstalledLiveRecordingRustAudio` also makes this artifact required,
even without the generic `-RequireInstalledLiveRecordingSmoke` flag. The report
must show a `tauri-supervised` sidecar runtime, healthy `apiVersion=1`/ready
state, positive app/backend PID and backend-port metadata, clean live recording
start/stop state, no non-recording samples during the recording window,
stability samples that cover at least half of the expected probe count for the
requested duration, and verified cleanup. Add
`-RequireInstalledLiveRecordingRustAudio` when the report is used as Rust
promotion evidence; that requires every stability sample to include compact
audio diagnostics proving `audioEngine=rust-wasapi`,
`activeCapture.frameSource=rust-frame-pipe`,
`activeCapture.rustPrewarmAdoption.adopted=true` with a redacted prewarm hash,
active callbacks, no frame-pipe sequence/protocol/prebuffer-order errors, and
`rustAudioFallbackCircuit.open=false`. The same compact diagnostics must show
`activeCapture.healthRestartCount=0`,
`activeCapture.healthRestartThrottleCount=0`, an empty
`activeCapture.lastHealthFailureReason`, and an empty
`activeCapture.lastHealthRestartError`, so a recovered active-capture stall does
not pass as stable installed evidence. The same gate rejects
`activeCapture.midSessionFailureReason`,
`activeCapture.lastRustAudioMidSessionFailureReason`, nested source
mid-session failures, and any `framePipeReaderEndReason` other than empty or
`running`; this prevents a broken Rust frame-pipe from passing merely because a
later fallback circuit or final snapshot looks healthy. Rust-audio promotion
evidence also requires `liveRecording.micAlwaysOn=true` and
`audioDiagnostics.microphone.micAlwaysOn=true` in every stability sample, so
the installed report proves the Always-On-Mic path was active instead of only
proving an on-demand live recording. The same installed report must now include
`liveRecording.postStopAudioDiagnostics`: after the stop response and idle
state transition, the smoke polls `/api/runtime/audio-diagnostics` until the
idle Rust prewarm is active again. Rust promotion validation requires
`prewarmEngine=rust-wasapi`, `prewarmActive=true`, positive
`prewarmActiveCaptureResumeReadyCount`, zero
`prewarmActiveCaptureResumeFailedCount`, and non-negative post-stop
`prewarmLastActiveCaptureResumeGapMs`,
`prewarmLastActiveCaptureStopToReadyMs`, and
`prewarmMaxActiveCaptureStopToReadyMs`. This turns the visible mic-light
off/on transition after pressing Stop into measured installer-path evidence.
For default-device release evidence, the
compact diagnostics must also show
`activeCapture.sourceEndpointSelectionMode=default` and
`activeCapture.sourceEndpointSelectionUsedDefault=true`; this proves the
installed WASAPI sidecar opened the Windows default endpoint rather than a
PortAudio-to-native hash mapping. The Rust callback, frame-pipe, and audio-frame
counters must also increase across stability samples, so a stale positive
diagnostics snapshot cannot satisfy long-recording evidence. The validator also
rejects raw
`SWD\MMDEVAPI\...` endpoint IDs and raw `\\.\pipe\scriber-*` pipe names in the
installed live-recording artifact. It complements the provider-backed
Python/Rust hot-path comparison; it does not replace transcript-quality
evidence. To produce installed Rust-audio evidence, run the installed smoke with
`-LiveRecordingAudioEngine rust-wasapi -LiveRecordingRustAudioCaptureMode
wasapi -LiveRecordingMicAlwaysOn`; the build wrapper exposes the same path as
`-InstallerLiveRecordingAudioEngine rust-wasapi
-InstallerLiveRecordingRustAudioCaptureMode wasapi
-InstallerLiveRecordingMicAlwaysOn`. When the smoke needs provider credentials
from a local/release env file, pass `-LiveRecordingEnvFile .env` plus an
explicit provider override such as `-LiveRecordingDefaultStt soniox
-LiveRecordingSonioxMode realtime`; the installer smoke, build wrapper, and
release-readiness runner expose the same controls as
`-InstallerLiveRecordingEnvFile` / `-InstalledLiveRecordingEnvFile` and matching
provider-mode parameters. Secret values are loaded into the child process
environment but are not written into the smoke report. When
`-RequireInstalledLiveRecordingRustAudio` is used, the release-readiness runner
also enables `-InstalledLiveRecordingMicAlwaysOn` automatically so the produced
report can satisfy the Rust-promotion validator. The release-readiness runner
can now run the same installed smoke directly with
`-RunInstalledLiveRecordingSmoke -InstalledLiveRecordingInstallerPath <setup.exe>
-RequireInstalledLiveRecordingRustAudio`.

When evaluating whether Tauri/Rust text injection can become more than an
opt-in path, require safe target-window evidence as well:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RequireTauriTextInjectionSmoke
```

This validates an existing `tauri-text-injection-smoke.json` from
`scripts\smoke_text_injection_target.py --method tauri`. That smoke must be run
from a Tauri-managed backend environment so `SCRIBER_SHELL_IPC_PIPE`,
`SCRIBER_SHELL_IPC_TOKEN`, and `SCRIBER_SHELL_IPC_API_VERSION` are present. The
artifact must not be validate-only evidence; it must show safe target-window
text arrival, `injectText` Shell IPC success, and both `clipboard_set` and
`paste` markers. It must also include structured clipboard restore evidence:
`restoreScheduled` must match `restore.scheduled`, restore status fields must be
typed, and restore errors or disabled restore do not satisfy release evidence.
Foreground diagnostics must be redacted: successful evidence must provide hashed
window diagnostics and must not expose raw window titles, HWNDs, process IDs, or
process names. The validator also rejects raw Shell IPC pipe names and
unredacted token-like values in the report. It is only the safe target gate.
Manual Notepad, Word,
Outlook, browser, Electron, elevated, and Remote Desktop target-app evidence is
still required before changing defaults.

When the readiness runner itself is launched inside that Tauri-managed backend
environment, it can produce the safe-target artifact directly:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunTauriTextInjectionSmoke `
  -RequireTauriTextInjectionSmoke
```

This invokes `scripts\smoke_text_injection_target.py --method tauri`, writes
`tauri-text-injection-smoke.json`, then passes it into the aggregate validator.
Use `-UseExistingTauriTextInjectionSmokeReport` when the smoke was already run.

For a default-path decision, require the full installed target-app matrix:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RequireTauriTextInjectionMatrix
```

This validates `tauri-text-injection-matrix.json`, an aggregate artifact whose
`scenarios` list contains real Tauri `injectText` reports. Build it from the
individual reports with `scripts\build_tauri_text_injection_matrix.py`.
Required scenario IDs are `notepad`, `word`, `outlook`, `browser-input`,
`browser-contenteditable`, `electron`, `elevated-target`, `elevated-scriber`,
`clipboard-text`, `clipboard-non-text`, `clipboard-locked`,
`restore-user-copy`, and `restore-same-text-copy`. `remote-desktop` is optional
when unavailable, but if present it must pass the same Shell IPC, target text,
and marker checks. Every scenario must also prove `preDelayMode=auto` in the
redacted Shell IPC payload, and the Word/Outlook scenarios must show a positive
applied `timingsMs.preDelay` so default evidence proves the Rust foreground
policy, not Python-side title heuristics. Every scenario must also carry the
same structured restore evidence as the safe smoke; restore errors or disabled
restore fail the matrix. Foreground diagnostics must remain hashed/redacted in
every scenario. The same redaction gate rejects raw Shell IPC pipe names and
unredacted token-like values in every scenario report.

The `clipboard-non-text` evidence must include an application-registered-only
clipboard case such as Chromium `HTML Format`/source metadata or RTF and verify
that the same registered format ids and bytes are restored. Keep predefined GDI
handle cases separate; they must fail closed rather than being read through
`GlobalSize`/`GlobalLock`.

The aggregate runner can also build the matrix artifact from already collected
scenario reports:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunTauriTextInjectionMatrixBuilder `
  -TauriTextInjectionMatrixInputDir tmp\hybrid-baseline\tauri-text-injection `
  -TauriTextInjectionMatrixUnsupportedOptional "remote-desktop=Remote Desktop is not available on this test machine" `
  -RequireTauriTextInjectionMatrix
```

This only aggregates real target-app reports; it does not replace the manual
Notepad/Word/Outlook/browser/Electron/elevated/clipboard scenario runs. Use
`-UseExistingTauriTextInjectionMatrixReport` to reuse a validated aggregate
artifact.

The microphone matrix can also be run directly with the same Rust promotion
gates:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_microphone_hardware_matrix.ps1 `
  -RequireRustEndpointInventory `
  -RequireDeviceRefreshEvidence
```

That direct gate captures before/after audio diagnostics, validates
`rustNativeEndpointInventoryChange`, requires the `rust-wasapi` inventory
source, checks expected added/removed/default-change labels, and rejects raw
IMMDevice endpoint IDs, raw `\\.\pipe\scriber-*` pipe names, and unredacted
token fields in the artifact. With `-RequireDeviceRefreshEvidence`, each
scenario also proves native DeviceMonitor events are active, the safety poll
interval remains sparse, and the smoke did not use forced per-poll refresh
requests. Use `-ForceRefreshEachPoll` only for diagnosing legacy fallback
behavior, not for Rust-promotion evidence.

The aggregate readiness runner can produce the same physical matrix artifacts
before final validation when an operator is present:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RunMicrophoneHardwareMatrix `
  -MicrophoneMatrixUsbLabel "USB Mic" `
  -MicrophoneMatrixDockLabel "Dock Mic" `
  -MicrophoneMatrixBluetoothLabel "Bluetooth Headset" `
  -MicrophoneMatrixFavoriteLabel "Favorite Mic" `
  -RequireRustAudioPromotionReadiness
```

`-RunMicrophoneHardwareMatrix` invokes
`scripts\run_microphone_hardware_matrix.ps1`, writes the eight scenario
artifacts into `-HardwareInputDir`, then runs the normal matrix validator and
final readiness validator. If native device-refresh evidence is required, the
aggregate runner rejects `-MicrophoneMatrixForceRefreshEachPoll`; Rust
promotion evidence must prove the native event-driven path, not a forced poll
loop.

The final readiness validator expects evidence for:

- physical microphone hardware matrix,
- Rust audio sidecar physical smoke, Rust endpoint inventory evidence, and
  native DeviceMonitor refresh evidence when hardening the Rust/WASAPI path,
- installed live-recording smoke for Rust/WASAPI release evidence,
- Tauri text-injection safe target smoke before promoting Tauri/Rust injection
  beyond opt-in,
- Tauri text-injection target-app matrix before changing text-injection
  defaults,
- media preparation smoke,
- runtime dependency footprint,
- signed updater publication,
- Authenticode validation,
- release artifact metadata consistency.

Local unsigned builds should remain red for signing/updater portions.

## Build Artifacts

Common generated evidence:

- `release-metadata\size-report.json`
- `release-metadata\build-timing.json`
- `release-metadata\media-preparation-smoke.json`
- `release-metadata\runtime-dependency-footprint.json`
- `tmp\rust-audio-sidecar-smoke.json`
- `tmp\rust-audio-prewarm-sidecar-smoke.json`
- `tmp\hybrid-baseline\tauri-text-injection-matrix.json`
- `tmp\frontend-browser-smoke.json`
- `tmp\installer-smoke\`

Installer speed evidence:

- Download `scriber-windows-release` from the relevant GitHub Actions run.
- Inspect `release-artifact-summary.json` first; it combines
  `build-timing.json`, `release-cache-summary.json`, and
  `tauri-bundle-log-summary.json`.
- If heavy rows are exact cache hits and `Tauri sidecar preparation` is already
  single-digit seconds, do not spend more time on Python dependencies,
  PyInstaller, FFmpeg, Rust audio sidecar, or `node_modules` caching.
- For signed tag releases after heavy caches are hot, inspect the Tauri bundle
  summary around `makensis`, updater signing, upload, and publication
  verification. A non-tag `NsisCompression=none` run is useful as a cache
  proof, but not as the final signed-release timing baseline.
- The current signed hot-tag baseline is `v0.4.21` / run `28999468872` from
  2026-07-09. It completed in about `3m57s` end-to-end; the build script took
  about `137.5s`, with `Tauri Windows bundle` at `122.0s` and sidecar
  preparation at `6.2s`. Heavy caches were exact hits. Treat future slowdowns
  from this shape as Tauri/NSIS/signing/upload regressions first, not
  dependency-cache regressions.
- The 2026-07-09 compression sweep kept the same exact heavy-cache shape and
  measured signed tag installer tradeoffs:
  `tauri-default` `137.5s` / `74.4 MiB`, `none` `58.2s` / `189.3 MiB`,
  `zlib` `72.4s` / `92.4 MiB`, and `bzip2` `76.9s` / `90.3 MiB`.
  The repository variable `SCRIBER_NSIS_COMPRESSION` is set to `bzip2` as the
  current release default because it saves about one minute compared with the
  Tauri default while adding about `15.9 MiB`, and it avoids the very large
  `none` installer.
- Main run `29002731350` confirmed the split compression behavior for non-tag
  builds: with `SCRIBER_NSIS_COMPRESSION=bzip2` set for signed tags, the main
  warmup still used `nsisCompression=none`, completed the job in `2m17s`, and
  spent `58.44s` inside `build_windows.ps1`.
- Main run `29003544425` tested removing the managed
  `dtolnay/rust-toolchain` setup in
  favor of preinstalled runner Rust. It failed as an optimization: the job took
  `8m9s`, `build_windows.ps1` took `413.9s`, and the Tauri bundle log showed
  `285` Cargo compile lines. Treat that path as rejected unless the Rust cache
  is intentionally rebuilt and remeasured.
- Main run `29004179335` verified the rollback to `dtolnay`: the job returned
  to `2m34s`, `build_windows.ps1` took `55.1s`, and the Tauri bundle log showed
  only the expected single `scriber-desktop` compile line.
- Release and hybrid workflows now pin that managed toolchain at `1.97.0`, the
  version behind the current hot cache. Toolchain upgrades must update the pin,
  rebuild the Rust cache, and prove a second hot run together.
- Non-tag runs after the metadata-only artifact change should no longer upload
  the full uncompressed `none` installer by default. Inspect
  `artifact-upload-mode.json` in `scriber-windows-release`; it should report
  `isTagRelease=false` and `uploadFullInstaller=false`. Signed `v*` runs must
  still report `uploadFullInstaller=true` and publish the installer plus `.sig`.

These are evidence artifacts, not durable docs. Do not copy their full contents
into permanent Markdown unless a concise current result belongs in
`README.md` or `docs/PERFORMANCE_AND_PACKAGING.md`.

## Meeting Route And Workspace Gates

Run the focused deterministic gates before the full suite:

```powershell
.\venv\Scripts\python.exe -m pytest tests/api/test_meeting_capture_routes.py tests/api/test_meeting_workspace_routes.py tests/api/test_meeting_processing_routes.py tests/api/test_meeting_artifact_routes.py tests/api/test_meeting_catalog_routes.py tests/api/test_meeting_readiness_routes.py tests/test_provider_transcript.py tests/test_meeting_finalizer.py tests/test_meeting_analysis.py tests/test_pipeline_stop.py tests/test_outlook_calendar.py tests/test_speaker_intelligence.py tests/data/test_meeting_store.py tests/data/test_audio_admission_store.py tests/test_meeting_api.py tests/test_web_api_lifecycle.py tests/test_meeting_capture.py tests/test_meeting_tts_puppeteer_smoke.py -q
cd Frontend
npm run check
npx tsx --test client/src/lib/meeting-playback.test.ts client/src/lib/meeting-controls.test.ts client/src/lib/meeting-cache.test.ts
cd ..
cargo build --locked --manifest-path native/scriber-audio-sidecar/Cargo.toml --target-dir Frontend/src-tauri/target
node scripts/stage_audio_worker.mjs --profile debug
cargo test --locked --manifest-path native/scriber-audio-sidecar/Cargo.toml --target-dir Frontend/src-tauri/target
cd Frontend/src-tauri
cargo test --lib
```

The Rust sidecar suite includes synthetic three-pipe meeting capture with shared
sequence/timestamps, render-active raw-to-clean energy telemetry, and AEC unit
tests for delayed echo attenuation plus double-talk preservation. Python gates
cover the sanitized native-stop telemetry contract, exact provider-time normalization,
chunk checksum/header quarantine, state recovery, PKCE/token redaction, speaker
embedding bounds, and analysis contracts. These deterministic tests do not
replace the physical Windows matrix listed in the roadmap. A signed release
must also confirm that `THIRD_PARTY_NOTICES.md` is present in installed resources
and that the optional WeSpeaker model is absent from the installer tree.
The admission tests additionally use two independent controllers on one SQLite
database: the losing controller must return 409 before native Shell IPC, an
expired claim may be replaced, stale release cannot delete its successor,
pause/resume retains Meeting ownership, graceful shutdown removes it, and a
fresh same-owner reacquisition cannot alias a locally remembered release even
when SQLite restarts its CAS generation.
The heartbeat race gate pre-transfers the pending claim before renewal and
requires adoption of the newer generation. Lease-only watchdog tests use the
store's returned expiry, block renewal beyond the deadline, and require native
stop before another controller can acquire. Two bounded stop failures trigger
an immediate renewal before another attempt; a transient renewal failure stays
on the short retry cadence rather than sleeping for the normal heartbeat.
Composition race tests block Meeting create/start/resume/reconnect and prove
loss cleanup never deadlocks with durable marking, while a lost Meeting drives
the capture watchdog to `capture_failed` without discarding completed chunks.

Long-Meeting deterministic coverage uses exactly 600 30-second intervals, or
18,000 seconds. Store tests prove schema-v3 base/delta recovery, a full base
every twentieth sequence, per-source frontiers, bounded/linear payload growth,
and recovery through a corrupt newest base using the redundant fallback.
Analysis tests use a 600-segment five-hour fixture to prove the 48,000-character
and 60-minute fast-path boundaries, 30,000-character and 30-minute map budgets,
concurrency two, reduce fan-in three, persistent partial-cache reuse, scoped
repair, valid citations, bounded analysis output, local merge of already
validated maps after a reducer timeout/length failure, and monotonic progress.
Finalizer/pipeline tests cover
the 30-minute lease with five-minute heartbeat, duration-scaled upload/batch/poll
timeouts, and equivalence of the timeline-sweep echo deduper to the prior exact
overlap/similarity behavior. These are accelerated invariants, not a physical
five-hour recording soak. Capability tests require five-hour support for the
bounded Soniox, AssemblyAI, Azure MAI, and Local ONNX routes, explicitly keep
the synchronous Deepgram route unverified, assert the model-aware
Soniox/Voxtral/Gladia duration ceilings, reject known
short/unverified whole-track routes, and verify that deduplicated chapters span
all merged citations. Import and finalizer tests prove an over-limit Gladia
track is rejected before normalization or any paid provider call.

The installed synthetic Meeting audio gate traverses the real REST, private
Shell IPC, Rust audio sidecar, three named frame pipes, Python level probe, and
cleanup path. It emits deterministic non-user microphone/system signals only
under explicit test flags and verifies that no audio is persisted or sent to a
provider:

The frontend browser Meeting flow additionally requires the final `playback_mix`
route, rejects the removed Mic/System track controls, seeks transcript timestamps
through that mix, opens the matching explicit speaker-assignment row from a
transcript speaker label, and verifies that the five-to-eight-second Meeting
speaker sample stays on the same full-mix URL.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\smoke_tauri_desktop.ps1 `
  -ExePath Frontend\src-tauri\target\release\scriber-desktop.exe `
  -VerifyMeetingAudioDeviceTest `
  -VerifyAudioSidecarCleanup `
  -OutputPath tmp\meeting-audio-device-e2e.json
```

For an installed-package build, add
`-RunInstallerMeetingAudioDeviceTestSmoke` to `scripts\build_windows.ps1`.

The physical installed Meeting stability gate is deliberately separate from
that deterministic short test. It runs exactly 60 seconds through the real
WASAPI microphone + loopback + LocalVQE v1.3 path, keeps the native-audio admission
lease alive, requires continuous frames from all three pipes, samples the full
process tree for CPU/working-set/private-bytes growth, plays one bounded
loopback tone, rejects transport errors or new audio artifacts, and requires a
strict uninstall:

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts\smoke_windows_installer.ps1 `
  -InstallerPath Frontend\src-tauri\target\release\bundle\nsis\Scriber_0.5.48_x64-setup.exe `
  -MeetingAudioSoakDurationSec 60 `
  -MeetingAudioSoakProbeIntervalSec 5 `
  -MaxMeetingAudioSoakWorkingSetGrowthMB 64 `
  -MaxMeetingAudioSoakPrivateBytesGrowthMB 64 `
  -MaxMeetingAudioSoakCpuPercent 10 `
  -VerifyUninstall `
  -OutputPath tmp\installed-meeting-audio-soak-60s.json
```

The equivalent build switch is `-RunInstallerMeetingAudioSoak`. The managed
backend normally caps the device-test endpoint at five seconds; only this
installed gate raises `SCRIBER_MEETING_DEVICE_TEST_MAX_DURATION_MS` to the
hard 60-second ceiling before process launch. Invalid values fail closed to
five seconds.

The local speech Meeting E2E goes beyond level statistics: Piper generates a
bounded German 48 kHz mono PCM fixture plus a separate bounded 16 kHz Live Mic
view of the same speech. The test-only Rust microphone source replays them
through the real three-pipe Meeting and Live Mic paths, and Puppeteer Core
drives the actual Tauri WebView2 controls. Final transcription stays on the
local ONNX provider. Provision Piper and its voice only below ignored `tmp/`
paths, then run:

```powershell
.\venv\Scripts\python.exe -m pip install --target tmp\meeting-tts\piper-runtime piper-tts==1.4.2
$env:PYTHONPATH = (Resolve-Path tmp\meeting-tts\piper-runtime).Path
.\venv\Scripts\python.exe -m piper.download_voices `
  --download-dir tmp\meeting-tts\voices de_DE-thorsten-medium
Remove-Item Env:PYTHONPATH

pwsh -NoProfile -ExecutionPolicy Bypass `
  -File scripts\smoke_meeting_tts_puppeteer.ps1 `
  -FfmpegPath "C:\Program Files\FFmpeg\bin\ffmpeg.exe" `
  -ModelCachePath "$HOME\.cache\huggingface\hub"
```

The runner pins Puppeteer Core in an isolated ignored directory, requires the
Tauri-supervised runtime, validates the `recording -> paused -> recording ->
ready` lifecycle plus canonical transcript segments and the persisted pause
gap, then sends `full_transcript` through the extracted Meeting Processing
route and waits for the second durable `finalizing -> ready` settlement. It
uses visible SPA navigation, waits for both the managed backend and the shared
frontend WebSocket before arming its browser-diagnostics window, and fails on
every page exception, console error, or unexpected request failure. Chromium's
exact `fetch` + `net::ERR_ABORTED` signal from deliberate React Query
cancellation is counted separately and is the only allowed request-abort kind.
That exception is fail-closed to GET requests in the named Meeting/Live-Mic
mutation and settlement phases and to at most six observations per phase; the
same signal in bootstrap, diagnostics, or an unlisted phase fails the gate.
The only allowed HTTP error pair is the detail and speaker-assignment GET that
can finish with `404` while the visible discard flow removes that exact
Meeting. Both paths, both generic Chromium console notices, the discard phase,
and the exact count of two must agree; any other `4xx`/`5xx` console error stays
fatal.
It
first calls the production Meeting Device Readiness capabilities, redacted
audio-device inventory, and ephemeral device-test routes from the real WebView;
the probe must report availability while confirming that no PCM was persisted
or sent to a provider. It
also exercises the extracted Meeting Workspace title, segment edit/search/
history/undo, and note paths plus the extracted Meeting Artifacts JSON/PDF
exports, email preview/draft, and private byte-range playback paths through the
production `create_app`, document renderer, public storage root, and SQLite
store. The review portion searches the corrected transcript through the visible
toolbar, requires a real match counter and enabled navigation, verifies the
default Follow state, uses Enter to start the matching saved-audio segment,
requires that segment to become playback-active, and persists a timestamp
bookmark through the production Meeting Notes route. The marker rail must be
visible before these actions; its bookmark remains part of the durable Meeting
detail rather than browser-only state. It finally reads the extracted Meeting
Catalog list and enriched detail,
confirms discard through the visible React dialog, and waits for both the UI
collection and durable SQLite catalogue to remove the Meeting. The same WebView
then navigates to Live Mic, starts and stops through the visible microphone
control, requires the production Rust-sidecar and ONNX path to persist a
completed transcript, and confirms the synthetic marker in the React transcript
surface. Its retained JSON contains hashes,
counts, states, and timings only—never audio, transcript text, credentials,
URLs, screenshots, personal paths, or raw process logs. Synthetic speech is a
deterministic regression gate; it does not replace physical microphone,
loopback, AEC/double-talk, conferencing-app, or long-soak evidence.

A failed run automatically retains its isolated `runtime-data` and raw
Vite/Tauri process logs under that ignored run directory; successful runs still
remove them unless `-KeepRuntimeData` is explicit. `failure-debug.json` is the
shareable, privacy-minimal diagnosis boundary: it contains only allowlisted
phases/states/error codes, counts, timings, and hashed Meeting/capture ids. The
retained runtime directory itself may contain the synthetic audio, transcript,
SQLite state, configuration, local paths, and raw logs. Keep it local, never
attach it as release evidence, and delete the failed run directory after the
investigation. The generated PCM fixture remains independently controlled by
`-KeepFixture` and is removed by default even after failure.

The desktop single-instance smoke also proves restore behavior, not merely
process exclusion. `-VerifySingleInstance` requires the second process to exit
without a new backend and the primary process to log
`single-instance main-window restore requested`; this protects tray-hidden or
temporarily invisible starts from becoming unreachable after a second launch.
The main-window close contract additionally requires Alt+F4/title-bar close to
hide rather than destroy the WebView, followed by a successful same-window
restore from the tray-safe single-instance path.

The real-browser frontend smoke includes a synthetic Meeting Workspace journey:
consent/start, pause, resume, stop/finalization, canonical transcript rendering,
MeetingAnalysisV1 generation, Action Item completion, speaker rename, Notes
autosave, cited chat, confirmed webhook delivery, independent playback mute
controls, a local-only microphone/loopback level test, visible live-provider
reconnect/recovery, and successful
JSON/Markdown/PDF/DOCX export requests. Long-duration UI gates preserve
`H:MM:SS` offsets, explicit Start/End/Duration fields, timestamp seeking,
checkpoint freshness, six-GiB storage readiness/estimated capacity, and narrow-
width action reachability. The live-STT unit gate additionally
forces send-side loss and repeated connection failures, proving one gap per
outage, bounded retry, clean stop, and timeline continuation. A simulated
`ENOSPC` writer additionally proves that an incomplete chunk is not persisted
and that the recorder exposes `disk_full` to the capture watchdog. It is a
UI/API-contract gate; it does not claim physical
microphone, loopback, AEC, or provider evidence.
Meeting interactions use real CDP pointer events after rendered/enabled,
viewport, occlusion, and layout-stability checks; native file-input injection
backs the import path. The gate must also enter Meetings after idle preloading
so a flat active-Meeting cache response can never be mistaken for infinite
history data.

To capture reviewable UI evidence from that same deterministic journey:

```powershell
scripts\project-python.cmd scripts\smoke_frontend_browser.py --routes /meetings `
  --output tmp\meeting-ui-screenshot-smoke.json `
  --evidence-dir output\playwright\meeting-ui
```

This writes start/readiness, start/device-test, live/recovered, and
post-analysis PNGs without
using personal meetings, calendar data, audio, or provider credentials.
Before React mounts, the same smoke blocks the main module once, seeds the
stored dark theme, and captures `dark-boot-shell.png`. The gate requires the
dark root class, a loaded/visible `favicon-dark.svg`, a hidden light logo, and
the expected dark background/foreground contrast before continuing with the
normal end-to-end journey.

The native Tauri window starts hidden with a dark fallback background. React's
saved-theme bridge applies the Windows chrome theme and then reveals the window;
a bounded three-second fallback prevents an initialization error from leaving
the app invisible. Verify cold dark-mode startup against the real release EXE,
because the browser boot-shell screenshot cannot detect a native WebView frame
shown before the document paints.

The synthetic gates above are necessary but cannot promote Meetings by
themselves. Prepare the real installed-app matrix with a specific installer:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_meeting_release_matrix.ps1 `
  -PlanOnly `
  -OutputDir tmp\meeting-release-matrix

powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_meeting_release_matrix.ps1 `
  -InitializeDrafts `
  -InstallerPath Frontend\src-tauri\target\release\bundle\nsis\Scriber_0.4.35_x64-setup.exe `
  -OutputDir tmp\meeting-release-matrix
```

Initialization creates 19 `meeting-release-draft-*.json` files. Drafts are
deliberately non-passing (`completed=false`, `operatorConfirmed=false`) and are
never matched by the release validator. For each profile, run the named real
scenario in the installed app, put redacted supporting files below the same
evidence directory, record objective measurements, and save the completed copy
as the corresponding `meeting-release-evidence-*.json` path from the runner
plan. Every artifact path must be relative and carry a matching SHA-256.

The technical privacy and regression areas are deliberately separate from the
held voiceprint corpus, EU legal/privacy approval, and signed-release profile.
This allows truthful incremental evidence without letting an unsigned build or
missing legal review pass the full matrix. Collect the two locally automatable
reports from the current installer with:

```powershell
scripts\project-python.cmd scripts\collect_meeting_support_bundle_evidence.py `
  --installed-smoke tmp\meeting-support-installed-current.json `
  --installer Frontend\src-tauri\target\release\bundle\nsis\Scriber_0.4.35_x64-setup.exe `
  --output-dir tmp\meeting-release-matrix-current `
  --app-version 0.4.35

scripts\project-python.cmd scripts\collect_meeting_regression_evidence.py `
  --installer Frontend\src-tauri\target\release\bundle\nsis\Scriber_0.4.35_x64-setup.exe `
  --browser-smoke tmp\meeting-ui-current-smoke.json `
  --build-timing Frontend\src-tauri\target\release\release-metadata\build-timing.json `
  --installed-smoke tmp\meeting-support-installed-current.json `
  --output-dir tmp\meeting-release-matrix-current `
  --app-version 0.4.35 `
  --python .\venv\Scripts\python.exe
```

The support collector accepts only the installed smoke's persisted structural
privacy audit after the temporary ZIP has been deleted. The regression
collector reruns Python, frontend, and both Rust suites and verifies the
Meeting browser E2E, installer packaging phases, installed cleanup, and the
real synthetic Mic/System/AEC frame-pipe gate. Both emit redacted summary
artifacts rather than raw logs or personal paths. Reinitializing drafts with a
new installer SHA archives mismatched drafts under `stale-drafts`; it never
silently reuses them or overwrites completed evidence.

Current local evidence for `v0.4.35` is under
`tmp/meeting-release-matrix-current-62a141`. It is bound to the unsigned local
installer SHA-256
`62a141b5f805ae0a61c2ab555b89fd489f6415293854af23601983ddb18a6af8`.
The partial validator accepts both completed technical reports with 1,670
automated checks and zero support-bundle privacy findings. It intentionally
does not satisfy physical Teams/Zoom/Meet audio routes, real Outlook accounts,
the held voice corpus, EU privacy approval, long soaks, or signed release gates.

The full matrix covers Teams Desktop, Zoom Desktop, Google Meet in Chrome, all
five audio routes, echo/double-talk/noise/multiple-speaker conditions, provider
and process recovery, corrupt-chunk and disk-full behavior, both Outlook account
types and sync failure modes, a 60-minute recording, a two-hour stability soak,
the held voiceprint corpus, support-bundle privacy, the separate EU voiceprint
legal/privacy review, the existing regression suite, and signed release assets.
Every Teams/Zoom/Meet profile must keep the conference client's own microphone
and camera active while Scriber captures; Scriber's Mic/System checks alone are
not coexistence evidence.
It enforces the plan thresholds: start <= 3 seconds, live interim P95 <= 2
seconds, measurable AEC reduction, no unmarked loss, exactly one gap per
intentional reconnect/resume, and crash loss <= the open 30-second chunk.
Those 60-minute/two-hour profiles remain the current minimum promotion matrix.
Before advertising the new five-hour target as physically release-qualified,
add an installed 18,000-second soak that records checkpoint age, process/handle
and memory slopes, disk headroom/peak use, sidecar health, finalizer lease
renewals, provider completion, playback seeking near hour boundaries, and
canonical transcript/analysis integrity. Accelerated five-hour fixtures do not
replace that evidence.

For an AEC profile, first create a dedicated remote-only calibration capture
session while system render audio is active, then pause once so its measurement
is sealed in `captureMetadata.nativeStopSessions`. Resume for the conversational
and double-talk portion. Record the calibration session's
`aecMetrics.echoReductionDb` and `renderActiveDurationMs` in the profile evidence;
do not interpret an entire mixed near-end conversation as echo-only reduction.

Validate the completed bundle directly:

```powershell
scripts\project-python.cmd scripts\validate_meeting_release_matrix.py `
  --input-dir tmp\meeting-release-matrix `
  --expected-app-version 0.4.35 `
  --output tmp\meeting-release-matrix\meeting-release-matrix-validation.json
```

Final hybrid readiness can make this matrix mandatory:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_hybrid_release_readiness.ps1 `
  -RequireMeetingReleaseMatrix `
  -MeetingReleaseMatrixDir tmp\meeting-release-matrix `
  -MeetingExpectedAppVersion 0.4.35 `
  <other signed-release evidence arguments>
```

The aggregate stays red unless all reports share one app version and installer
SHA-256 and prove both Authenticode validity and Tauri updater-signature
verification. Matrix JSON must never contain audio, transcript text, tokens,
raw endpoint IDs, webhook secrets, voiceprint BLOBs, embeddings, or personal
data. `--allow-partial` and `--allow-unsigned-installer` exist only for focused
diagnosis and incremental evidence inspection; neither proves full release
readiness.
