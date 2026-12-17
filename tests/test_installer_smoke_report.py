from __future__ import annotations

import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from scripts.ci.validate_installer_smoke_report import ReportValidationError, validate_report

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "ci" / "validate_installer_smoke_report.py"


@pytest.fixture
def smoke(tmp_path):
    installer = tmp_path / "Scriber_0.5.140_x64-setup.exe"
    installer.write_bytes(b"existing downloaded installer fixture")
    # Windows report shape with the required v0.5.140 shell-panic evidence.
    frontend = {
        "verified": True,
        "source": "tauri-webview",
        "backendStaticFallbackAvailable": False,
        "backendStaticFallbackStatusCode": 404,
        "tauriOriginCors": True,
        "privateNetworkPreflight": True,
        "runtimeCorsVerified": True,
        "webViewReady": True,
        "webViewTauriRuntime": True,
    }
    support = {
        "verified": True,
        "tokenProtected": True,
        "unauthorizedStatus": 401,
        "redactionVerified": True,
        "meetingPrivacy": {
            "verified": True,
            "sensitiveFindingCount": 0,
            "audioAbsent": True,
            "transcriptStoresAbsent": True,
            "outlookCredentialArtifactsAbsent": True,
            "webhookSecretArtifactsAbsent": True,
            "voiceprintArtifactsAbsent": True,
        },
    }
    ownership = {"verified": True, "source": "tauri-webview", "backendFrontendAssetTreesAbsent": True}
    polishing = {
        "ok": True,
        "cpuFallback": True,
        "bundledGgufCount": 0,
        "primaryBackend": "vulkan",
        "version": {"exitCode": 0},
    }
    shell_panic = {"verified": True, "panicDetected": False, "inspectedBytes": 0}
    report = {
        "installer": str(installer.resolve()),
        "ok": True,
        "ready": True,
        "cleanupVerified": True,
        "runtimeMode": "tauri-supervised",
        "launchKind": "sidecar",
        "desktopSmokeExitCode": 0,
        "shellPanicCheck": deepcopy(shell_panic),
        "cleanInstall": {
            "ok": True,
            "ready": True,
            "cleanupVerified": True,
            "runtimeMode": "tauri-supervised",
            "launchKind": "sidecar",
            "processExitCode": 0,
            "shellPanicCheck": deepcopy(shell_panic),
            "frontend": deepcopy(frontend),
            "supportBundle": deepcopy(support),
        },
        "frontend": frontend,
        "supportBundle": support,
        "frontendAssetOwnership": ownership,
        "localPolishingRuntime": polishing,
        "upgrade": {
            "verified": True,
            "sentinelPreserved": True,
            "retiredApplicationModuleRemoved": True,
            "secondCleanupVerified": True,
            "secondRuntimeMode": "tauri-supervised",
            "secondLaunchKind": "sidecar",
            "shellPanicCheck": deepcopy(shell_panic),
            "frontend": deepcopy(frontend),
            "supportBundle": deepcopy(support),
            "frontendAssetOwnership": deepcopy(ownership),
            "localPolishingRuntime": deepcopy(polishing),
        },
        "meetingResources": {
            "verified": True,
            "localVqeNoticePresent": True,
            "optionalWeSpeakerModelAbsent": True,
            "diarizationWorker": {
                "ok": True,
                "optionalModelsAbsent": True,
                "selfTest": {"loadsModels": False, "loadsUserAudio": False, "memoryLimit": "jobObject"},
            },
        },
        "mediaPreparation": {
            "verified": True,
            "requireFfprobe": True,
            "report": {
                "ok": True,
                "mediaTools": {"requireFfprobe": True},
                "summary": {"failedChecks": 0, "passedChecks": 5, "totalChecks": 5},
                "checks": [
                    {"name": "file_upload_compression", "ok": True},
                    {"name": "video_upload_audio_extraction", "ok": True},
                    {"name": "youtube_post_download_normalization", "ok": True, "inputRemoved": True},
                    {"name": "azure_mai_audio_preparation", "ok": True, "temporaryFileCleaned": True},
                    {"name": "ffprobe_duration_probe", "ok": True, "ffprobeAvailable": True},
                ],
            },
        },
        "uninstall": {
            "attempted": True,
            "verified": True,
            "installArtifactsRemoved": True,
            "dataDirPreserved": True,
            "remainingInstallArtifacts": [],
        },
    }
    return report, installer


def _change(report, field, value):
    names = field.split(".")
    target = report
    for name in names[:-1]:
        target = target[name]
    target[names[-1]] = value


def test_complete_real_shaped_report_accepts_existing_installer(smoke) -> None:
    report, installer = smoke
    validate_report(report, installer=installer)


@pytest.mark.parametrize("prefix", ("", "cleanInstall.", "upgrade."))
@pytest.mark.parametrize("mode", ("missing", "panic"))
def test_each_installed_launch_requires_complete_panic_free_evidence(smoke, prefix, mode) -> None:
    report, installer = smoke
    stage = report if not prefix else report[prefix.removesuffix(".")]
    if mode == "missing":
        del stage["shellPanicCheck"]
    else:
        stage["shellPanicCheck"]["panicDetected"] = True
    with pytest.raises(ReportValidationError, match="shellPanicCheck"):
        validate_report(report, installer=installer)


@pytest.mark.parametrize(
    "mode",
    (
        "unverified",
        "verified-integer",
        "panic-integer",
        "missing-count",
        "negative-count",
        "boolean-count",
        "oversized-count",
    ),
)
def test_shell_panic_evidence_enforces_strict_types_and_bounds(smoke, mode) -> None:
    report, installer = smoke
    evidence = report["shellPanicCheck"]
    if mode == "unverified":
        evidence["verified"] = False
    elif mode == "verified-integer":
        evidence["verified"] = 1
    elif mode == "panic-integer":
        evidence["panicDetected"] = 0
    elif mode == "missing-count":
        del evidence["inspectedBytes"]
    elif mode == "negative-count":
        evidence["inspectedBytes"] = -1
    elif mode == "boolean-count":
        evidence["inspectedBytes"] = False
    else:
        evidence["inspectedBytes"] = 8 * 1024 * 1024 + 1
    with pytest.raises(ReportValidationError, match="shellPanicCheck"):
        validate_report(report, installer=installer)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ok", False),
        ("ok", 1),
        ("runtimeMode", "external-attached"),
        ("launchKind", "source"),
        ("desktopSmokeExitCode", 1),
        ("desktopSmokeExitCode", False),
        ("cleanInstall.ok", False),
        ("cleanInstall.processExitCode", 1),
        ("cleanInstall.frontend.webViewReady", False),
        ("cleanInstall.supportBundle.meetingPrivacy.audioAbsent", False),
        ("upgrade.verified", False),
        ("upgrade.sentinelPreserved", False),
        ("upgrade.retiredApplicationModuleRemoved", False),
        ("upgrade.secondRuntimeMode", "external-attached"),
        ("upgrade.frontend.webViewReady", False),
        ("upgrade.supportBundle.redactionVerified", False),
        ("upgrade.frontendAssetOwnership.verified", False),
        ("upgrade.localPolishingRuntime.ok", False),
        ("frontend.backendStaticFallbackAvailable", True),
        ("frontend.backendStaticFallbackStatusCode", 200),
        ("frontend.privateNetworkPreflight", False),
        ("supportBundle.tokenProtected", False),
        ("supportBundle.unauthorizedStatus", 200),
        ("supportBundle.meetingPrivacy.sensitiveFindingCount", 1),
        ("supportBundle.meetingPrivacy.outlookCredentialArtifactsAbsent", False),
        ("frontendAssetOwnership.backendFrontendAssetTreesAbsent", False),
        ("meetingResources.diarizationWorker.selfTest.loadsUserAudio", True),
        ("localPolishingRuntime.cpuFallback", False),
        ("localPolishingRuntime.bundledGgufCount", False),
        ("localPolishingRuntime.version.exitCode", 1),
        ("mediaPreparation.requireFfprobe", False),
        ("mediaPreparation.report.summary.failedChecks", 1),
        ("uninstall.installArtifactsRemoved", False),
        ("uninstall.dataDirPreserved", False),
        ("uninstall.remainingInstallArtifacts", ["scriber-desktop.exe"]),
    ],
)
def test_failed_or_wrongly_typed_required_gate_is_rejected(smoke, field, value) -> None:
    report, installer = smoke
    _change(report, field, value)
    with pytest.raises(ReportValidationError):
        validate_report(report, installer=installer)


@pytest.mark.parametrize("field", ("ok", "upgrade", "uninstall"))
def test_missing_required_evidence_is_rejected(smoke, field) -> None:
    report, installer = smoke
    del report[field]
    with pytest.raises(ReportValidationError, match="Missing required smoke field"):
        validate_report(report, installer=installer)


@pytest.mark.parametrize("mode", ("missing", "duplicate", "failed", "truthy", "ffprobe", "cleanup"))
def test_media_summary_cannot_hide_incomplete_or_failed_individual_checks(smoke, mode) -> None:
    report, installer = smoke
    checks = report["mediaPreparation"]["report"]["checks"]
    if mode == "missing":
        checks.pop()
    elif mode == "duplicate":
        checks[1] = deepcopy(checks[0])
    elif mode == "failed":
        checks[0]["ok"] = False
    elif mode == "truthy":
        checks[0]["ok"] = 1
    elif mode == "ffprobe":
        checks[4]["ffprobeAvailable"] = False
    else:
        checks[3]["temporaryFileCleaned"] = False
    with pytest.raises(ReportValidationError):
        validate_report(report, installer=installer)


@pytest.mark.parametrize("mode", ("different", "relative", "missing", "directory"))
def test_installer_identity_cannot_be_replaced_or_omitted(smoke, tmp_path, mode) -> None:
    report, installer = smoke
    if mode == "different":
        other = tmp_path / "another-installer.exe"
        other.write_bytes(installer.read_bytes())
        report["installer"] = str(other)
    elif mode == "relative":
        report["installer"] = installer.name
    elif mode == "missing":
        installer.unlink()
    else:
        installer = tmp_path
        report["installer"] = str(installer)
    with pytest.raises((ReportValidationError, OSError)):
        validate_report(report, installer=installer)


@pytest.mark.parametrize("mode", ("valid", "false", "invalid-json"))
def test_cli_exits_nonzero_unless_complete_existing_evidence_passes(smoke, tmp_path, mode) -> None:
    report, installer = smoke
    path = tmp_path / "smoke.json"
    if mode == "false":
        report["upgrade"]["verified"] = False
    payload = "{" if mode == "invalid-json" else json.dumps(report)
    path.write_text(payload, encoding="utf-8-sig")
    result = subprocess.run(
        [sys.executable, str(HELPER), "--report", str(path), "--installer", str(installer)],
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == (0 if mode == "valid" else 1), result.stderr
    assert installer.read_bytes() == b"existing downloaded installer fixture"


def test_sha256_binding_accepts_identical_downloaded_copy_and_rejects_mismatch(smoke, tmp_path) -> None:
    import hashlib

    report, built_installer = smoke
    downloaded_installer = tmp_path / "downloaded" / built_installer.name
    downloaded_installer.parent.mkdir(parents=True)
    downloaded_installer.write_bytes(built_installer.read_bytes())

    digest = hashlib.sha256(built_installer.read_bytes()).hexdigest()
    report["installerSha256"] = digest
    validate_report(report, installer=downloaded_installer)

    # Corrupting the downloaded installer must fail closed even when the built file matches.
    downloaded_installer.write_bytes(b"corrupted downloaded bytes")
    with pytest.raises(ReportValidationError, match="installerSha256 does not match"):
        validate_report(report, installer=downloaded_installer)

    # Restoring the downloaded bytes while mutating the smoked file must also fail closed.
    downloaded_installer.write_bytes(built_installer.read_bytes())
    built_installer.write_bytes(b"mutated after smoke")
    with pytest.raises(ReportValidationError, match="no longer match"):
        validate_report(report, installer=downloaded_installer)

    # Invalid SHA-256 format is rejected.
    report["installerSha256"] = "not-a-sha256"
    with pytest.raises(ReportValidationError, match="installerSha256"):
        validate_report(report, installer=downloaded_installer)
