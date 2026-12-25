from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from script_cases import ScriptCase, ScriptResult, run_script_cases

from scripts.perf.runtime_attestation import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "run_python314_upgrade_acceptance.ps1"


def _source() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_gate_binds_each_public_installer_identity() -> None:
    source = _source()

    assert 'BaselineRepository = "MyButtermilk/Scriber"' in source

    assert '[string]$BaselineTag = "v0.5.169"' in source
    assert '[ValidateSet("v0.5.47", "v0.5.169")]' in source
    for version, abi in (("0.5.47", "314"), ("0.5.169", "315")):
        name = f"python-{abi}-upgrade-from-v{version}.json"
        manifest = json.loads((REPO_ROOT / "packaging" / name).read_text(encoding="utf-8"))
        anchor = manifest["sourceRelease"]
        assert f'BaselineManifestFile = "{name}"' in source
        assert f'BaselineManifestContract = "{manifest["contract"]}"' in source
        assert f'BaselineCommit = "{anchor["commitSha"]}"' in source
        assert f"BaselineReleaseId = {anchor['releaseId']}" in source
        assert f"BaselineAssetId = {anchor['installer']['assetId']}" in source
        assert f"BaselineInstallerLength = [int64]{anchor['installer']['length']}" in source
        assert f'BaselineInstallerName = "{anchor["installer"]["name"]}"' in source
        assert f'BaselineInstallerSha256 = "{anchor["installer"]["sha256"]}"' in source

    assert "validate_python314_upgrade_manifest.py" in source
    assert "--installer $BaselineInstallerPath" in source


def test_gate_requires_candidate_and_source_tree_binding() -> None:
    source = _source()

    for parameter in (
        "BaselineInstallerPath",
        "CandidateInstallerPath",
        "CandidateRuntimeAttestationPath",
        "PythonExecutable",
        "SourceCommit",
        "SourceTreeSha256",
    ):
        position = source.index(f"${parameter}")
        assert "[Parameter(Mandatory = $true)]" in source[max(0, position - 180) : position]

    assert "scripts\\perf\\runtime_attestation.py" in source
    assert "git-worktree-sha256-v1" in source
    assert "source.contentSha256 -ceq $SourceTreeSha256" in source
    assert "source.head -ceq $SourceCommit" in source


def test_gate_has_no_dynamic_or_encoded_powershell_execution() -> None:
    source = _source()
    lowered = source.casefold()

    forbidden = (
        "invoke-expression",
        "scriptblock]::create",
        "scriptblock::create",
        "-encodedcommand",
        "-enc ",
        "frombase64string",
        "powershell.exe -command",
        "pwsh.exe -command",
    )
    for marker in forbidden:
        assert marker not in lowered
    assert not re.search(r"(?im)(?:^|[;&|]\s*)iex(?:\s|$)", source)
    assert "SimulateUpgrade" not in source


def test_gate_performs_real_two_installer_clean_upgrade_parity() -> None:
    source = _source()
    baseline_smoke = source.index("-InstallerPath $BaselineInstallerPath")
    sentinel = source.index("python315-upgrade-user-data-sentinel-v1")
    candidate_overlay = source.index("-FilePath $CandidateInstallerPath", sentinel)

    assert baseline_smoke < sentinel < candidate_overlay
    assert 'ArgumentList @("/S", "/D=$upgradeInstallRoot")' in source
    assert "Wait-CandidateUpgradeInstallStable" in source
    assert "$stableMatches -ge 3" in source
    assert "Compare-InstalledTreeInventory" in source
    assert "[string]$left.path -cne [string]$right.path" in source
    assert "[int64]$left.length -ne [int64]$right.length" in source
    assert "[string]$left.sha256 -cne [string]$right.sha256" in source


def test_both_runners_check_the_installed_runtime_before_and_after() -> None:
    assert f"$attestationPayload.schemaVersion -eq {SCHEMA_VERSION} -and" in _source()
    correctness = SCRIPT.with_name("run_python314_o0_full_local_correctness.ps1")
    assert f"$attestationInput.schemaVersion -ne {SCHEMA_VERSION} -or" in correctness.read_text(encoding="utf-8")
    for runner in (SCRIPT, SCRIPT.with_name("run_python314_o0_full_local_correctness.ps1")):
        source = runner.read_text(encoding="utf-8")
        assert 'Join-Path $PSScriptRoot "assert_python315_o0_runtime.ps1"' in source
        assert source.count("Assert-O0Runtime -InstallRoot") == 2


RUNTIME_CASES = {
    "ok": "",
    "feature": "runtime_is_not_official_o0",
    "version": "runtime_is_not_official_o0",
    "digest": "python315_dll_identity_mismatch",
    "no-abi3t": "missing_abi3t_compatibility_dll",
    "python314.dll": "obsolete_python_abi_artifact_present",
    "nested/mod.CP313-WIN_AMD64.PYD": "obsolete_python_abi_artifact_present",
}


def _write_runtime(install_root: Path, case: str) -> None:
    backend = install_root / "backend"
    internal = backend / "_internal"
    internal.mkdir(parents=True)
    data = b"python315"
    (internal / "python315.dll").write_bytes(data)
    if case != "no-abi3t":
        (internal / "python3t.dll").write_bytes(b"abi3t")
    dll = {
        "sha256": "0" * 64 if case == "digest" else hashlib.sha256(data).hexdigest(),
        "length": len(data),
    }
    policy = {
        "python": {"version": "3.15.30" if case == "version" else "3.15.3", "cacheTag": "cpython-315"},
        "sourceRuntimeDll": dll,
        "runtimeFlavor": "Official",
        "variantId": "O0",
        "tailCallInterpreter": case != "feature",
        "jit": {"available": True, "expected": False, "active": False},
    }
    (backend / "runtime-layer-manifest.json").write_text(json.dumps({"runtimePolicy": policy}), encoding="utf-8")
    if case.endswith((".dll", ".PYD")):
        artifact = internal / case
        artifact.parent.mkdir(exist_ok=True)
        artifact.write_bytes(b"old")


@pytest.fixture(scope="module")
def runtime_checks(tmp_path_factory: pytest.TempPathFactory) -> dict[str, ScriptResult]:
    root = tmp_path_factory.mktemp("o0-runtime")
    cases = []
    for index, case in enumerate(RUNTIME_CASES):
        _write_runtime(root / str(index), case)
        cases.append(
            ScriptCase(SCRIPT.with_name("assert_python315_o0_runtime.ps1"), {"InstallRoot": str(root / str(index))})
        )
    return dict(zip(RUNTIME_CASES, run_script_cases(root, cases, shell="pwsh"), strict=True))


@pytest.mark.parametrize(("case", "error"), RUNTIME_CASES.items())
def test_installed_o0_runtime_checks(runtime_checks, case: str, error: str) -> None:
    result = runtime_checks[case]
    if error:
        assert result.failed and error in result.output, result.output
    else:
        assert not result.failed, result.output
        assert "python315DllSha256" in result.output


def test_gate_preserves_user_data_and_strictly_checks_uninstall_cleanup() -> None:
    source = _source()

    assert "Invoke-StrictUninstall" in source
    assert "installRootRemoved" in source
    assert "Get-ScopedScriberProcesses" in source
    assert "Get-ScopedUninstallEntries" in source
    assert "dataSentinelPreserved" in source
    assert "strictUninstallAndDataPreservation" in source
    assert "Remove-Item -LiteralPath $upgradeDataRoot" not in source
    assert "Remove-Item -Recurse" not in source


def test_gate_writes_one_atomic_bounded_evidence_contract() -> None:
    source = _source()

    assert "[AllowEmptyCollection()]" in source
    assert 'Contract = "ScriberPython315UpgradeAcceptanceV1"' in source
    assert "Write-AtomicJson" in source
    assert "Move-Item -LiteralPath $temporary -Destination $Path -Force" in source
    assert "clean = $null" in source
    assert "upgrade = $null" in source
    assert "inventory = $cleanInventory" in source
    assert "inventory = $upgradeInventory" in source
    assert "output_path_overlaps_install_or_data" in source
    assert "Test-StrictDescendantPath -Path $WorkRoot -Parent $allowedScratchRoot" in source
