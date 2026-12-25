from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from script_cases import ScriptCase, ScriptResult, run_script_cases

from scripts import new_meeting_release_evidence
from src.version import __version__

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER = REPO_ROOT / "scripts" / "run_meeting_release_matrix.ps1"
STALE_DRAFT = "meeting-release-draft-automated-regression-suite.json"
OLD_INSTALLER_SHA256 = hashlib.sha256(b"first installer fixture").hexdigest()


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ScriptResult, ScriptResult]:
    """Initializing starts Python once per profile, so plan and initialize only once."""
    root = tmp_path_factory.mktemp("release-matrix")
    installer = root / "Scriber_0.4.35_x64-setup.exe"
    installer.write_bytes(b"synthetic installer fixture")
    output = root / "matrix"
    stale = output / STALE_DRAFT
    arguments = ["--profile", "automated-regression-suite", "--app-version", __version__]
    arguments += ["--installer-sha256", OLD_INSTALLER_SHA256, "--output", str(stale)]
    assert new_meeting_release_evidence.main(arguments) == 0
    draft = json.loads(stale.read_text(encoding="utf-8"))
    draft["notes"] = "operator work in progress"
    stale.write_text(json.dumps(draft), encoding="utf-8")
    plan, initialize = run_script_cases(
        root,
        [
            ScriptCase(RUNNER, {"PlanOnly": True, "OutputDir": str(root / "plan")}),
            ScriptCase(RUNNER, {"InitializeDrafts": True, "OutputDir": str(output), "InstallerPath": str(installer)}),
        ],
    )
    return output, plan, initialize


def test_plan_only_lists_all_real_release_profiles(runs) -> None:
    _output, result, _initialize = runs

    assert not result.failed, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["planOnly"] is True
    assert payload["appVersion"] == __version__
    assert payload["readyForDraftInitialization"] is False
    assert len(payload["profiles"]) == 19
    assert {item["profile"] for item in payload["profiles"]} >= {
        "teams-laptop-speakerphone",
        "zoom-wired-headset",
        "meet-bluetooth-headset",
        "outlook-work-school",
        "recording-60m",
        "stability-2h",
        "voiceprint-held-corpus",
        "support-bundle-privacy",
        "eu-voiceprint-privacy-review",
        "automated-regression-suite",
        "signed-release",
    }
    assert "validate_meeting_release_matrix.py" in payload["validationCommand"]


def test_initialize_creates_non_passing_sha_bound_drafts(runs) -> None:
    output, _plan, result = runs

    assert not result.failed, result.output
    drafts = sorted(output.glob("meeting-release-draft-*.json"))
    assert len(drafts) == 19
    payload = json.loads(drafts[0].read_text(encoding="utf-8"))
    assert payload["completed"] is False
    assert payload["operatorConfirmed"] is False
    assert payload["build"]["installedApp"] is True
    assert payload["build"]["signedInstaller"] is False
    assert payload["build"]["authenticodeValid"] is False
    assert payload["build"]["updaterSignatureVerified"] is False
    assert len(payload["build"]["installerSha256"]) == 64
    assert not list(output.glob("meeting-release-evidence-*.json"))


def test_runner_source_keeps_drafts_separate_from_accepted_evidence() -> None:
    source = RUNNER.read_text(encoding="utf-8")

    assert "meeting-release-draft-{0}.json" in source
    assert "meeting-release-evidence-{0}.json" in source
    assert "Get-AuthenticodeSignature" in source
    assert "Do not store audio, transcript text, tokens" in source


def test_reinitialize_archives_drafts_bound_to_an_old_installer(runs) -> None:
    output, _plan, result = runs

    assert not result.failed, result.output
    current = json.loads((output / STALE_DRAFT).read_text(encoding="utf-8"))
    assert current["build"]["installerSha256"] == hashlib.sha256(b"synthetic installer fixture").hexdigest()
    archived = list((output / "stale-drafts").glob("*.json"))
    assert len(archived) == 1
    assert archived[0].name.startswith("meeting-release-draft-automated-regression-suite-")
    stale = json.loads(archived[0].read_text(encoding="utf-8"))
    assert stale["build"]["installerSha256"] == OLD_INSTALLER_SHA256
    assert stale["notes"] == "operator work in progress"
