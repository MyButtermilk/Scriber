from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from script_cases import ScriptCase, run_script_cases

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "build_tauri_backend_sidecar.ps1"


def _minimal_repo(root: Path) -> None:
    contract = root / "backend_runtime" / "contract.py"
    contract.parent.mkdir(parents=True)
    contract.write_text("RUNTIME_CONTRACT_REVISION = 4\n", encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="Windows sidecar build path semantics")
def test_sidecar_rejects_unsafe_output_roots_before_writing(tmp_path: Path) -> None:
    import _winapi

    repo = tmp_path / "Scriber"
    sibling = tmp_path / "Scriber-escape"
    external = tmp_path / "external"
    repo.mkdir()
    external.mkdir()
    _minimal_repo(repo)
    _winapi.CreateJunction(str(external), str(repo / "build-link"))

    prefix_sibling, reparse_ancestor = run_script_cases(
        tmp_path,
        [
            ScriptCase(SCRIPT, {"RepoRoot": str(repo), "PythonPath": sys.executable, "DistRoot": str(root / "dist")})
            for root in (sibling, repo / "build-link")
        ],
    )

    assert prefix_sibling.failed
    assert "DistRoot" in prefix_sibling.output
    assert not sibling.exists()
    assert reparse_ancestor.failed
    assert "reparse point" in reparse_ancestor.output.lower()
    assert not (external / "dist").exists()


def test_sidecar_revalidates_recursive_targets_before_mutation() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    boundary = source[source.index("function Assert-UnderRoot") : source.index("function Invoke-TimedStep")]
    assert "$prefix = $rootFull + [System.IO.Path]::DirectorySeparatorChar" in boundary
    assert "StartsWith($rootFull," not in boundary
    assert "path must not contain a reparse point" in boundary
    assert "tree must not contain a reparse point" in boundary

    sync = source[
        source.index("function Sync-DirectoryContents") : source.index("function Get-RustAudioSidecarInputManifest")
    ]
    validation = sync.index("-Path $TargetDir -Label $TargetLabel -Recurse")
    creation = sync.index("New-Item -ItemType Directory")
    deletion = sync.index("Remove-Item -LiteralPath $targetFile.FullName")
    assert validation < creation < deletion

    for label in (
        "Stable media tools cleanup",
        "Rust diarization prestage cleanup",
        "Rust diarization prestage final cleanup",
        "Frozen backend runtime build path",
        "Rust diarization parallel cleanup root",
    ):
        assert f'-Label "{label}" -Recurse' in source
