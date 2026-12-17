from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "run_installer_size_packet.ps1"
SOURCE = SCRIPT.read_text(encoding="utf-8")


def _function_source(name: str) -> str:
    match = re.search(
        rf"(?ms)^function {re.escape(name)} \{{.*?(?=^function |\Z)",
        SOURCE,
    )
    assert match is not None, f"missing PowerShell function: {name}"
    return match.group(0)


def test_upgrade_uses_one_deadline_from_launcher_through_exact_inventory() -> None:
    body = _function_source("Invoke-BaselineToCandidateUpgradeGate")

    deadline = body.index("$upgradeDeadline = [DateTimeOffset]::UtcNow.AddSeconds(60)")
    start = body.index("$process = Start-Process")
    wait = body.index("$process.WaitForExit($remainingLauncherMs)")
    barrier = body.index("Wait-CandidateUpgradeInstallStable")
    inventory = body.index("Assert-InstalledPayloadMatchesInventory", barrier)

    assert deadline < start < wait < barrier < inventory
    assert body.count("[DateTimeOffset]::UtcNow.AddSeconds(60)") == 1
    assert "-PassThru -Wait" not in SOURCE
    assert "-Wait" not in _function_source("Invoke-ExactUninstaller")


def test_unexpected_reparse_difference_is_never_hashed() -> None:
    difference = _function_source("Get-InstalledPayloadFirstDifference")
    unexpected_start = difference.index("if (-not $hasExpected)")
    missing_start = difference.index("if (-not $hasActual)", unexpected_start)
    unexpected = difference[unexpected_start:missing_start]

    reparse = unexpected.index("[System.IO.FileAttributes]::ReparsePoint")
    guarded_hash = unexpected.index('$actualSha256 = if ($actualIsReparse) { "" } else { Get-Sha256File')
    assert reparse < guarded_hash
    assert "$actualLength = if ($actualIsReparse) { [int64]-1 }" in unexpected


def test_failed_upgrade_detail_artifact_redacts_paths_and_stack_traces() -> None:
    writer = _function_source("Write-UpgradeGateDetailArtifact")
    redaction = _function_source("New-RedactedInstalledPayloadDifference")

    assert '$safeRelativePath = "redacted"' in redaction
    assert "InstallerResearchUpgradeGateDetailV1" in writer
    assert ".Exception.ToString()" not in writer
    assert ".ScriptStackTrace" not in writer
