from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def test_meeting_speech_smoke_uses_puppeteer_against_real_webview2() -> None:
    powershell = _read("scripts/smoke_meeting_tts_puppeteer.ps1")
    driver = _read("scripts/smoke_meeting_tts_puppeteer.mjs")
    combined = f"{powershell}\n{driver}".lower()

    assert "puppeteer-core" in combined
    assert "playwright" not in combined
    assert "--remote-debugging-address=127.0.0.1" in powershell
    assert 'browserTransport: "webview2-remote-debugging"' in driver
    assert 'runtime?.runtimeMode === "tauri-supervised"' in driver
    assert "page.$eval(selector, (button)" in driver
    assert 'page.on("pageerror", (error)' in driver
    assert "page.goto(" not in driver
    assert "'a[href=\"/meetings\"]'" in driver
    assert "diagnostics.consoleErrorCount > 0" in driver
    assert "diagnostics.pageErrorCount > 0" in driver
    assert "diagnostics.requestFailureCount > 0" in driver
    assert 'activePhase = "validate-browser-diagnostics"' in driver
    assert '"validate-browser-diagnostics": "webview_page_error"' in driver
    assert '"validate-page-errors"' not in driver
    assert '"validate-browser-diagnostics", "complete"' in powershell
    assert '"validate-page-errors"' not in powershell
    assert "request.resourceType()" in driver
    assert "request.failure()?.errorText" in driver
    assert "isExpectedFetchAbort(request, activePhase, expectedAbortCount)" in driver
    assert "expectedFetchAbortCountsByPhase.set(activePhase, expectedAbortCount + 1)" in driver
    assert "expectedFetchAbortCount" in driver
    assert "requestFailureKind(request, activePhase)" in driver
    assert "requestFailureKinds" in driver
    assert "let browserDiagnosticsArmed = false;" in driver
    assert 'data-websocket-connected="true"' in driver
    meetings_page = "\n".join(
        [
            _read("Frontend/client/src/pages/Meetings.tsx"),
            *(
                p.read_text(encoding="utf-8")
                for p in sorted((REPO_ROOT / "Frontend/client/src/components/meeting").glob("*.ts*"))
            ),
        ]
    )
    websocket_context = _read("Frontend/client/src/contexts/WebSocketContext.tsx")
    assert 'console.error("WebSocket error:"' not in websocket_context
    assert 'console.debug("WebSocket transport error; automatic reconnect is pending.")' in websocket_context
    assert 'data-websocket-connected={meetingWsConnected ? "true" : "false"}' in meetings_page
    for test_id in ("meeting-title-edit", "meeting-title-input", "meeting-title-save"):
        assert f'data-testid="{test_id}"' in meetings_page
        assert f'[data-testid="{test_id}"]' in driver
    review_toolbar = _read("Frontend/client/src/components/meeting/MeetingReviewToolbar.tsx")
    for test_id in (
        "meeting-review-search",
        "meeting-review-match-count",
        "meeting-review-next",
        "meeting-review-follow",
        "meeting-review-bookmark",
        "meeting-review-timeline",
    ):
        assert f'data-testid="{test_id}"' in review_toolbar
        assert f'[data-testid="{test_id}"]' in driver
    for test_id in (
        "meeting-segment-edit-${segment.id}",
        "meeting-segment-edit-input-${segment.id}",
        "meeting-segment-edit-save-${segment.id}",
        "meeting-segment-undo-${segment.id}",
    ):
        assert f"data-testid={{`{test_id}`}}" in meetings_page
    for test_id in (
        "meeting-segment-edit-${segmentId}",
        "meeting-segment-edit-input-${segmentId}",
        "meeting-segment-edit-save-${segmentId}",
        "meeting-segment-undo-${segmentId}",
    ):
        assert test_id in driver
    diagnostics_arm = driver.index("browserDiagnosticsArmed = true;")
    backend_ready = driver.index("const { health, runtime } = await waitForManagedBackend(")
    assert diagnostics_arm > backend_ready
    for action in ("pause", "resume", "stop"):
        assert f'clickControl(\n      page,\n      meetingId,\n      "{action}"' in driver
    assert 'activePhase = "rename-meeting-workspace"' in driver
    assert 'activePhase = "validate-meeting-readiness"' in driver
    assert '"/api/meetings/capabilities"' in driver
    assert '"/api/meetings/audio-devices"' in driver
    assert '"/api/meetings/device-test"' in driver
    assert 'response.request().method() === "PATCH"' in driver
    assert 'activePhase = "save-meeting-workspace-note"' in driver
    assert 'activePhase = "review-meeting-transcript"' in driver
    assert 'activePhase = "bookmark-meeting-moment"' in driver
    assert 'response.request().method() === "PUT"' in driver
    assert 'activePhase = "reprocess-meeting-transcript"' in driver
    assert '{ mode: "full_transcript" }' in driver
    assert 'activePhase = "validate-meeting-artifacts"' in driver
    assert 'activePhase = "validate-meeting-catalog"' in driver
    assert 'activePhase = "discard-meeting-through-ui"' in driver
    assert 'activePhase = "start-live-mic-through-ui"' in driver
    assert 'activePhase = "stop-live-mic-through-ui"' in driver
    assert 'activePhase = "validate-live-mic-transcript"' in driver
    assert '"/api/live-mic/start"' in driver
    assert '"/api/live-mic/stop-request"' in driver
    assert '"/api/transcripts?type=mic&limit=10"' in driver
    assert '"#live-mic-toggle-button"' in driver
    assert "'[data-testid=\"live-mic-transcript-output\"]'" in driver
    assert "<LiveTranscript" in _read("Frontend/client/src/pages/LiveMic.tsx")
    assert 'data-testid="live-mic-transcript-output"' in _read(
        "Frontend/client/src/components/live-mic/LiveTranscript.tsx"
    )
    for owner in ("meeting-detail", "active-meeting"):
        assert f'[data-testid="{owner}-${{action}}"]' in driver
        for action in ("pause", "resume", "stop"):
            assert f'data-testid="{owner}-{action}"' in meetings_page
    assert '"/export/json"' in driver
    assert '"/export/pdf"' in driver
    assert '"/email-preview"' in driver
    assert '"/export-email"' in driver
    assert '"Range": "bytes=0-3"' in driver
    assert "meetingCatalogListVerified: true" in driver
    assert "meetingCatalogDetailVerified: true" in driver
    assert "meetingCatalogDiscardVerified: true" in driver
    assert "meetingReviewVerified: true" in driver
    assert "meetingBookmarkVerified: true" in driver
    assert "liveMicStartVerified: true" in driver
    assert "liveMicStopVerified: true" in driver
    assert "liveMicTranscriptVerified: true" in driver
    assert '"SCRIBER_DEFAULT_STT" = "onnx_local"' in powershell


def test_meeting_device_test_gate_requires_all_three_active_sources() -> None:
    script = """
import { meetingDeviceTestPassed } from './scripts/lib/meeting_device_test_gate.mjs';
const active = {
  available: true,
  audioPersisted: false,
  audioSentToProvider: false,
  sources: {
    microphone: { frames: 2, audioFrames: 320, active: true, errorCode: '' },
    system: { frames: 2, audioFrames: 320, active: true, errorCode: '' },
    mic_clean: { frames: 2, audioFrames: 320, active: true, errorCode: '' },
  },
};
const cases = [
  active,
  { ...active, sources: {} },
  { ...active, sources: { ...active.sources, system: { ...active.sources.system, active: false } } },
  { ...active, sources: { ...active.sources, mic_clean: { ...active.sources.mic_clean, frames: 0 } } },
];
process.stdout.write(JSON.stringify(cases.map(meetingDeviceTestPassed)));
"""

    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == [True, False, False, False]


def test_browser_diagnostics_allow_only_bounded_get_aborts_in_known_phases() -> None:
    script = """
import { expectedFetchAbortAllowed } from './scripts/lib/browser_diagnostics_gate.mjs';
const abortedGet = { resourceType: 'fetch', method: 'GET', errorText: 'net::ERR_ABORTED' };
const cases = [
  expectedFetchAbortAllowed(abortedGet, 'wait-recording', 0),
  expectedFetchAbortAllowed(abortedGet, 'bootstrap', 0),
  expectedFetchAbortAllowed({ ...abortedGet, method: 'POST' }, 'wait-recording', 0),
  expectedFetchAbortAllowed({ ...abortedGet, errorText: 'net::ERR_FAILED' }, 'wait-recording', 0),
  expectedFetchAbortAllowed(abortedGet, 'wait-recording', 6),
];
process.stdout.write(JSON.stringify(cases));
"""

    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == [True, False, False, False, False]


def test_browser_diagnostics_allow_only_the_two_exact_discard_404s() -> None:
    script = """
import {
  expectedMeetingDiscardConsoleAllowed,
  expectedMeetingDiscardNotFoundAllowed,
} from './scripts/lib/browser_diagnostics_gate.mjs';
const meetingId = '0123456789abcdef0123456789abcdef';
const observedPaths = new Set();
const detail = `/api/meetings/${meetingId}`;
const assignments = `${detail}/speaker-assignments`;
const allowedDetail = expectedMeetingDiscardNotFoundAllowed(
  { status: 404, method: 'GET', path: detail },
  'discard-meeting-through-ui',
  observedPaths,
);
observedPaths.add(detail);
const allowedAssignments = expectedMeetingDiscardNotFoundAllowed(
  { status: 404, method: 'GET', path: assignments },
  'discard-meeting-through-ui',
  observedPaths,
);
observedPaths.add(assignments);
const cases = [
  allowedDetail,
  allowedAssignments,
  expectedMeetingDiscardNotFoundAllowed(
    { status: 404, method: 'GET', path: `${detail}/deliveries` },
    'discard-meeting-through-ui',
    new Set(),
  ),
  expectedMeetingDiscardNotFoundAllowed(
    { status: 500, method: 'GET', path: detail },
    'discard-meeting-through-ui',
    new Set(),
  ),
  expectedMeetingDiscardNotFoundAllowed(
    { status: 404, method: 'POST', path: detail },
    'discard-meeting-through-ui',
    new Set(),
  ),
  expectedMeetingDiscardNotFoundAllowed(
    { status: 404, method: 'GET', path: detail },
    'validate-meeting-catalog',
    new Set(),
  ),
  expectedMeetingDiscardNotFoundAllowed(
    { status: 404, method: 'GET', path: detail },
    'discard-meeting-through-ui',
    observedPaths,
  ),
  expectedMeetingDiscardConsoleAllowed(
    { type: 'error', text: 'Failed to load resource: the server responded with a status of 404 (Not Found)' },
    'discard-meeting-through-ui',
    0,
  ),
  expectedMeetingDiscardConsoleAllowed(
    { type: 'error', text: 'Failed to load resource: the server responded with a status of 500 (Internal Server Error)' },
    'discard-meeting-through-ui',
    0,
  ),
];
process.stdout.write(JSON.stringify(cases));
"""

    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == [True, True, False, False, False, False, False, True, False]


def test_every_driver_phase_is_mapped_and_preserved_by_the_orchestrator() -> None:
    driver = _read("scripts/smoke_meeting_tts_puppeteer.mjs")
    powershell = _read("scripts/smoke_meeting_tts_puppeteer.ps1")
    active_phases = set(re.findall(r'activePhase = "([a-z0-9-]+)"', driver))
    code_block = driver.split("const codes = {", maxsplit=1)[1].split("};", maxsplit=1)[0]
    mapped_phases = set(re.findall(r'^\s*(?:"([a-z0-9-]+)"|([a-z0-9-]+)):', code_block, re.MULTILINE))
    mapped_phases = {quoted or bare for quoted, bare in mapped_phases}
    allowlist_block = powershell.split("$allowedDriverPhases = @(", maxsplit=1)[1].split("\n        )", maxsplit=1)[0]
    allowed_phases = set(re.findall(r'"([a-z0-9-]+)"', allowlist_block))

    assert active_phases - {"complete"} <= mapped_phases
    assert active_phases <= allowed_phases


def test_meeting_speech_smoke_keeps_pcm_in_explicit_synthetic_path() -> None:
    powershell = _read("scripts/smoke_meeting_tts_puppeteer.ps1")
    generator = _read("scripts/generate_meeting_tts_fixture.py")
    sidecar = "\n".join(
        [
            _read("Frontend/src-tauri/src/audio_sidecar.rs"),
            *(
                p.read_text(encoding="utf-8")
                for p in sorted((REPO_ROOT / "Frontend/src-tauri/src").glob("audio_sidecar_*.rs"))
            ),
        ]
    )
    fixture_env = "SCRIBER_RUST_AUDIO_SYNTHETIC_MIC_PCM_S16LE_48000_MONO_PATH"
    live_mic_fixture_env = "SCRIBER_RUST_AUDIO_SYNTHETIC_LIVE_MIC_PCM_S16LE_16000_MONO_PATH"

    assert fixture_env in powershell
    assert fixture_env in sidecar
    assert live_mic_fixture_env in powershell
    assert live_mic_fixture_env in sidecar
    assert '$LiveMicPcmPath = Join-Path $ArtifactDir "live-mic.pcm"' in powershell
    assert '"-ar", "16000"' in powershell
    assert '"SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE" = "1"' in powershell
    assert '"SCRIBER_RUST_AUDIO_SYNTHETIC_SIGNAL" = "0"' in powershell
    assert '"SCRIBER_RUST_AUDIO_WASAPI_CAPTURE" = "0"' in powershell
    assert 'request.capture_kind.eq_ignore_ascii_case("microphone")' in sidecar
    assert "*sample_rate == request.sample_rate" in sidecar
    assert "request.sample_rate != *expected_sample_rate || request.channels != 1" in sidecar
    assert "if !path.is_absolute()" in sidecar
    assert "const SYNTHETIC_PCM_MAX_BYTES: u64 = 64 * 1024 * 1024" in sidecar
    assert "MAX_FIXTURE_BYTES = 64 * 1024 * 1024" in generator
    assert '"--noise-scale",\n                "0"' in generator
    assert '"pcm_s16le_48000_mono"' in generator


def test_meeting_speech_smoke_artifacts_are_privacy_minimal() -> None:
    driver = _read("scripts/smoke_meeting_tts_puppeteer.mjs")
    success_start = driver.index("    return {\n      schemaVersion: 1,\n      ok: true,")
    success_end = driver.index("    };\n  } finally", success_start)
    success_result = driver[success_start:success_end]

    for expected in (
        "meetingIdHash",
        "observedStates",
        "segmentCount",
        "transcriptCharacterCount",
        "audioGapCount",
        "meetingCapabilitiesVerified",
        "meetingAudioDevicesVerified",
        "meetingDeviceTestVerified",
        "workspaceTitleVerified",
        "workspaceSegmentVerified",
        "workspaceNoteVerified",
        "meetingReprocessVerified",
        "meetingArtifactJsonVerified",
        "meetingArtifactDocumentVerified",
        "meetingArtifactEmailVerified",
        "meetingArtifactPlaybackVerified",
        "meetingCatalogListVerified",
        "meetingCatalogDetailVerified",
        "meetingCatalogDiscardVerified",
        "liveMicStartVerified",
        "liveMicStopVerified",
        "liveMicTranscriptVerified",
        "diagnostics",
        "meetingDebug",
    ):
        assert expected in success_result
    for forbidden in (
        "sessionToken",
        "baseUrl",
        "transcript:",
        "segments:",
        "audioGaps:",
        "screenshot",
    ):
        assert forbidden not in success_result
    assert "sanitizeMessage(error)" in driver
    assert "await fs.rename(temporary, resolved)" in driver


def test_driver_bootstrap_failure_emits_bounded_meeting_debug() -> None:
    completed = subprocess.run(
        ["node", str(REPO_ROOT / "scripts" / "smoke_meeting_tts_puppeteer.mjs")],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 1
    payload = json.loads(completed.stderr.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert payload["phase"] == "bootstrap"
    assert payload["diagnostics"] == {
        "consoleErrorCount": 0,
        "expectedFetchAbortCount": 0,
        "expectedMeetingDiscardConsoleCount": 0,
        "expectedMeetingDiscardNotFoundCount": 0,
        "pageErrorCount": 0,
        "requestFailureCount": 0,
        "requestFailureKinds": {},
    }
    assert payload["meetingDebug"] == {
        "providerPhase": "not_started",
        "meetingIdHash": None,
        "captureIdHash": None,
        "meetingState": None,
        "finalProvider": None,
        "segmentCount": None,
        "errorCode": "harness_configuration_invalid",
    }
    assert set(payload["meetingDebug"]) == {
        "providerPhase",
        "meetingIdHash",
        "captureIdHash",
        "meetingState",
        "finalProvider",
        "segmentCount",
        "errorCode",
    }


def test_meeting_speech_smoke_owns_and_cleans_only_its_process_tree() -> None:
    powershell = _read("scripts/smoke_meeting_tts_puppeteer.ps1")

    assert "A Scriber desktop process is already running" in powershell
    assert "Get-ProcessDescendantHandles" in powershell
    assert "$null = $process.Handle" in powershell
    assert "CreationDate, ExecutablePath" in powershell
    assert "[System.StringComparison]::OrdinalIgnoreCase" in powershell
    assert "$Process.Kill()" in powershell
    assert "Stop-Process -Id" not in powershell
    assert "SCRIBER_TAURI_SMOKE_SHELL_MENU_TRIGGER_FILE" in powershell
    assert "Tauri shell did not exit through the bounded smoke Quit path" in powershell
    assert "$driverSucceeded = $false" in powershell
    assert "$driverSucceeded = $true" in powershell
    assert "if ($driverSucceeded -and -not $KeepRuntimeData)" in powershell
    assert '$FailureDebugPath = Join-Path $ArtifactDir "failure-debug.json"' in powershell
    assert "Write-AtomicJson -Path $FailureDebugPath -Value $failureReport" in powershell
    assert '$runPhase = "verify-owned-process-cleanup"' in powershell
    assert 'throw "Meeting E2E cleanup did not complete successfully."' in powershell
    assert "$redirectOwner.Dispose()" in powershell
    assert "if ($driverSucceeded)" in powershell
    assert "$viteDescendantProcesses = @()" in powershell
    assert "Get-ProcessDescendantHandles -RootProcess $viteProcess" in powershell
    assert "$rootSnapshotTicks - $rootStartTicks" in powershell
    assert "foreach ($owned in $viteDescendantProcesses)" in powershell
    assert "Remove-ContainedDirectory" in powershell
    assert "$driverStdout = @(& $NodePath @driverArguments)" in powershell
    assert "$driverExitCode = $LASTEXITCODE" in powershell
    success_output = powershell.rindex("[pscustomobject]@{")
    assert success_output > powershell.index("Write-AtomicJson -Path $FailureDebugPath")
    main_finally = powershell.index("} finally {", powershell.index('$runPhase = "prepare-harness"'))
    assert success_output > main_finally


def test_powershell_preparation_failure_retains_debug_data_but_removes_pcm(
    tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell 7 is required for the Windows Meeting harness")

    artifact_dir = tmp_path / "meeting-failure"
    runtime_dir = artifact_dir / "runtime-data"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "probe.txt").write_text("synthetic-local-state", encoding="utf-8")
    (artifact_dir / "vite.stderr.log").write_text("synthetic-log", encoding="utf-8")
    (artifact_dir / "meeting-mic.pcm").write_bytes(b"synthetic-pcm")
    env = os.environ.copy()
    env["SCRIBER_MEETING_E2E_TEST_PREPARATION_FAILURE"] = "1"

    completed = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "scripts" / "smoke_meeting_tts_puppeteer.ps1"),
            "-ArtifactDir",
            str(artifact_dir),
        ],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert '"ok":true' not in completed.stdout.replace(" ", "").lower()
    report = json.loads((artifact_dir / "failure-debug.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["failureLayer"] == "orchestrator"
    assert report["failurePhase"] == "prepare-harness"
    assert report["errorCode"] == "meeting_e2e_prepare_harness_failed"
    assert report["meetingDebug"] == {
        "providerPhase": "not_started",
        "meetingIdHash": None,
        "captureIdHash": None,
        "meetingState": None,
        "finalProvider": None,
        "segmentCount": None,
        "errorCode": None,
    }
    assert report["observedStates"] == []
    assert report["diagnostics"] == {
        "consoleErrorCount": None,
        "pageErrorCount": None,
        "requestFailureCount": None,
    }
    assert isinstance(report["timings"]["elapsedMs"], int)
    assert report["timings"]["elapsedMs"] >= 0
    assert report["retention"] == {
        "runtimeDataRetained": True,
        "rawLogsRetained": True,
        "fixtureRetained": False,
        "containsSensitiveLocalData": True,
    }
    assert report["cleanupVerified"] is True
    assert (runtime_dir / "probe.txt").is_file()
    assert (artifact_dir / "vite.stderr.log").is_file()
    assert not (artifact_dir / "meeting-mic.pcm").exists()


def test_powershell_cleanup_failure_cannot_emit_success(
    tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell 7 is required for the Windows Meeting harness")

    artifact_dir = tmp_path / "meeting-cleanup-failure"
    runtime_dir = artifact_dir / "runtime-data"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "probe.txt").write_text("synthetic-local-state", encoding="utf-8")
    (artifact_dir / "tauri.stderr.log").write_text("synthetic-log", encoding="utf-8")
    (artifact_dir / "meeting-mic.pcm").write_bytes(b"synthetic-pcm")
    env = os.environ.copy()
    env["SCRIBER_MEETING_E2E_TEST_CLEANUP_FAILURE"] = "1"

    completed = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "scripts" / "smoke_meeting_tts_puppeteer.ps1"),
            "-ArtifactDir",
            str(artifact_dir),
        ],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert '"ok":true' not in completed.stdout.replace(" ", "").lower()
    report = json.loads((artifact_dir / "failure-debug.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["failureLayer"] == "orchestrator"
    assert report["failurePhase"] == "verify-owned-process-cleanup"
    assert report["errorCode"] == "meeting_e2e_verify_owned_process_cleanup_failed"
    assert report["cleanupVerified"] is False
    assert report["retention"] == {
        "runtimeDataRetained": True,
        "rawLogsRetained": True,
        "fixtureRetained": False,
        "containsSensitiveLocalData": True,
    }
    assert (runtime_dir / "probe.txt").is_file()
    assert (artifact_dir / "tauri.stderr.log").is_file()
    assert not (artifact_dir / "meeting-mic.pcm").exists()


def test_failure_debug_report_has_only_bounded_diagnostic_fields() -> None:
    powershell = _read("scripts/smoke_meeting_tts_puppeteer.ps1")
    report_start = powershell.index("        $failureReport = [ordered]@{")
    report_end = powershell.index("        try {", report_start)
    report = powershell[report_start:report_end]

    for expected in (
        "failureLayer",
        "failurePhase",
        "providerPhase",
        "meetingIdHash",
        "captureIdHash",
        "meetingState",
        "finalProvider",
        "segmentCount",
        "errorCode",
        "observedStates",
        "diagnostics",
        "timings",
        "runtimeDataRetained",
        "rawLogsRetained",
        "fixtureRetained",
        "containsSensitiveLocalData",
        "cleanupVerified",
    ):
        assert expected in report
    for forbidden in (
        "errorMessage",
        "transcript",
        "captureMetadata",
        "sessionToken",
        "baseUrl",
        "audioGaps",
        "screenshot",
        "ArtifactDir",
        "DataDir",
    ):
        assert forbidden not in report
