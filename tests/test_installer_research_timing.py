from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_windows.ps1"
TIMING_SCRIPT = REPO_ROOT / "scripts" / "measure_installer_research.ps1"
SIDECAR_SCRIPT = REPO_ROOT / "scripts" / "build_tauri_backend_sidecar.ps1"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _function(source: str, name: str, next_name: str) -> str:
    start = source.index(f"function {name}")
    end = source.index(f"function {next_name}", start)
    return source[start:end]


def test_research_sidecar_fails_closed_instead_of_installing_pyinstaller() -> None:
    build = _read(BUILD_SCRIPT)
    sidecar_arguments = _function(build, "New-SidecarBuildScriptArguments", "Write-BuildTimingReport")
    initial_arguments = sidecar_arguments.split("if (-not $resolvedResearchBuildRoot)", 1)[0]
    assert '"-InstallPyInstaller"' not in initial_arguments
    assert "if (-not $resolvedResearchBuildRoot)" in sidecar_arguments
    assert '$sidecarArgs += "-InstallPyInstaller"' in sidecar_arguments
    assert '$env:PIP_NO_INDEX = "1"' in build

    sidecar = _read(SIDECAR_SCRIPT)
    guard = sidecar.index("if ($DeterministicResearchMetadata -and $InstallPyInstaller)")
    resolution = sidecar.index("$RepoRoot = (Resolve-Path $RepoRoot).Path")
    assert guard < resolution
    assert "network installation is forbidden" in sidecar


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse-point behavior")
def test_timing_rejects_a_reparse_ancestor_before_creating_scratch(tmp_path: Path, create_directory_link) -> None:
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not powershell:
        pytest.skip("PowerShell is not available on this host")
    fake_repo = tmp_path / "repo"
    external = tmp_path / "external"
    fake_repo.mkdir()
    external.mkdir()
    create_directory_link(fake_repo / "tmp", external)

    completed = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-File",
            str(TIMING_SCRIPT),
            "-RunId",
            "12345678-1234-4234-8234-123456789abc",
            "-PacketId",
            "packet-1",
            "-ParentChampionId",
            "baseline",
            "-SourceCommit",
            "0" * 40,
            "-BaselineInstallerPath",
            "missing-baseline.exe",
            "-CandidateInstallerPath",
            "missing-candidate.exe",
            "-RepoRoot",
            str(fake_repo),
            "-ExpectedVersion",
            "1.0.0",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode != 0
    assert "reparse point" in (completed.stdout + completed.stderr).lower()
    assert not (external / "installer-research-timing").exists()


def test_installer_timing_json_redacts_personal_absolute_paths() -> None:
    timing = _read(TIMING_SCRIPT)

    assert "installerPath = $BaselineInstallerPath" not in timing
    assert "installerPath = $CandidateInstallerPath" not in timing
    assert "Convert-ToRelativePath" in timing
    assert "Get-RedactedErrorMessage" in timing


def test_installer_timing_script_avoids_dynamic_powershell_execution() -> None:
    timing = _read(TIMING_SCRIPT)

    assert "Assert-SafeInstallRoot" in timing
    assert "Assert-NoReparsePath" in timing
    assert "Remove-TargetRegistryEntries" in timing
    assert "outsideTimedIntervals = $true" in timing
    forbidden = (
        "Invoke-" + "Expression",
        "-Encoded" + "Command",
        "FromBase64" + "String",
    )
    for literal in forbidden:
        assert literal not in timing
    assert not re.search(
        r"\b(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\b[^\r\n]{0,240}-Command\b",
        timing,
        flags=re.IGNORECASE,
    )
