from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_installer_size_packet.ps1"
SOURCE = SCRIPT.read_text(encoding="utf-8")

MANDATORY_GATES = {
    "frozenRuntimeImports",
    "mediaPreparation",
    "youtubeWorkflow",
    "liveMic",
    "meetingCapture",
    "diarization",
    "pdfDocxExport",
    "desktopFrontend",
    "cleanInstallUpgradeUninstall",
    "licenseSupplyChain",
}


def _function_source(name: str) -> str:
    match = re.search(
        rf"(?ms)^function {re.escape(name)} \{{(?P<body>.*?)(?=^function |^\$canonicalRunId\s*=)",
        SOURCE,
    )
    assert match, f"missing PowerShell function {name}"
    return match.group("body")


def test_entrypoint_has_only_the_frozen_public_arguments() -> None:
    parameter_block = SOURCE.split("$ErrorActionPreference", 1)[0]
    names = re.findall(r"\[(?:string|switch)\]\$(\w+)", parameter_block)
    assert names == ["RunId", "Mode", "RunTiming"]
    assert '[ValidateSet("baseline-1", "candidate", "final-1", "final-2")]' in parameter_block
    for forbidden in ("BuildRoot", "InstallRoot", "PythonExecutable", "PairCount", "Compression", "Threshold"):
        assert f"]${forbidden}" not in parameter_block


def test_invalid_run_id_is_a_parse_and_safe_failure_smoke() -> None:
    if os.name != "nt":
        pytest.skip("The installer packet producer is Windows-only.")
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-File",
            str(SCRIPT),
            "-RunId",
            "invalid",
            "-Mode",
            "baseline-1",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 2
    payload = json.loads((completed.stdout + completed.stderr).strip())
    assert payload == {
        "ok": False,
        "packetProducerContract": "InstallerSizePacketProducerV1",
        "schemaVersion": 1,
        "errorCode": "invalid_run_id",
    }
    rendered = json.dumps(payload)
    assert str(ROOT) not in rendered
    assert str(Path.home()) not in rendered


def test_full_payload_build_is_explicit_hermetic_and_unsigned() -> None:
    body = _function_source("Invoke-FullInstallerBuild")
    for fragment in (
        '-Bundles @("nsis")',
        '-NsisCompression "bzip2"',
        "-UseProfileBFfmpeg",
        "-ValidateSlimMediaTools",
        "-PythonExecutable $Python",
        "-ResearchBuildRoot $BuildRoot",
        "-ResearchToolchainManifest $ToolchainManifest",
    ):
        assert fragment in body
    assert "EnableTauriUpdater" not in body
    assert "SignUpdaterArtifacts" not in body
    assert "Authenticode" not in body
    assert "FastLocalInstaller" not in body
    assert "TAURI_SIGNING_PRIVATE_KEY" in SOURCE
    assert 'Remove-Item -LiteralPath "Env:$name"' in SOURCE


def test_every_mandatory_gate_is_declared_and_final_modes_require_all_external_gates() -> None:
    gate_block = SOURCE.split("$gateDefinitions = [ordered]@{", 1)[1].split("$gates = [ordered]@{}", 1)[0]
    assert set(re.findall(r"(?m)^\s{8}([A-Za-z][A-Za-z0-9]+)\s*=", gate_block)) == MANDATORY_GATES
    assert ('$expectedKind -in @("baseline-replica", "final-replica") -and -not $allExternalGatesPassed') in SOURCE
    assert 'throw "mandatory_functional_gate_failed"' in SOURCE


def test_paths_and_cleanup_are_strictly_scoped() -> None:
    assert '"autoresearch-results\\installer-size"' in SOURCE
    assert "Assert-StrictDescendant" in SOURCE
    assert "Assert-NoReparsePath" in SOURCE
    assert "Remove-ScopedTree" in SOURCE
    assert "Assert-NoReparsePath -Root $RepoRoot -Path $Root" in _function_source("Remove-ScopedTree")
    for forbidden in ("Invoke-Expression", "EncodedCommand", "Start-Job", "Remove-Item $HOME"):
        assert forbidden not in SOURCE


def test_toolchain_and_environment_are_reattested_before_archiving() -> None:
    build = SOURCE.index("$buildCommandEvidenceSha = Invoke-FullInstallerBuild")
    reattest = SOURCE.index("$postBuildEnvironment = Ensure-HermeticEnvironment")
    archive = SOURCE.index("$archivedInstaller = Join-Path $artifactRoot")
    assert build < reattest < archive
    reattest_block = SOURCE[reattest:archive]
    assert "-VerifyOnly" in reattest_block
    assert "$postBuildToolchain = Assert-ToolchainManifest" in reattest_block
    toolchain_body = _function_source("Assert-ToolchainManifest")
    assert "frontendNodeModules" in toolchain_body
    assert "Assert-NsisTreeIdentity" in toolchain_body
    assert "Get-PlainTreeIdentity" in _function_source("Assert-NsisTreeIdentity")


def test_build_evidence_is_retained_and_path_redacted_by_shape() -> None:
    assert "InstallerResearchBuildEvidenceV1" in SOURCE
    block = SOURCE.split("$buildEvidence = [ordered]@{", 1)[1].split("Write-JsonAtomic -Path $buildEvidencePath", 1)[0]
    assert "installerPath" not in block
    assert "buildRoot" not in block
    assert "treeSha256" in block
    assert "toolchain" in block
