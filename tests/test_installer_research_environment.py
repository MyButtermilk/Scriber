from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts import write_installer_research_environment_manifest as environment_manifest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_ID = "12345678-1234-4234-8234-123456789abc"


def test_preparer_scripts_avoid_unsafe_powershell_and_ambient_python() -> None:
    env_script = (REPO_ROOT / "scripts/prepare_installer_research_environment.ps1").read_text(encoding="utf-8")
    toolchain_script = (REPO_ROOT / "scripts/prepare_installer_research_toolchain.ps1").read_text(encoding="utf-8")

    for script in (env_script, toolchain_script):
        assert "Assert-NoReparsePath" in script
        assert "Invoke-Expression" not in script
        assert "EncodedCommand" not in script
        assert "ExecutionPolicy Bypass" not in script
    assert "Get-Command python" not in env_script
    assert "--no-index" in env_script
    assert "SHASUMS256.txt" in toolchain_script
    assert "Get-FileHash" in toolchain_script
    assert "nsisTree" in toolchain_script
    assert "frontendNodeModules" in toolchain_script


def test_environment_manifest_is_path_redacted_and_stable(tmp_path: Path, monkeypatch) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "example-1.0-py3-none-any.whl").write_bytes(b"wheel")
    requirement = tmp_path / "requirements.txt"
    requirement.write_text("example==1.0\n", encoding="utf-8")
    distributions = [
        {
            "name": "example",
            "version": "1.0",
            "recordSha256": "1" * 64,
            "fileCount": 1,
            "installedBytes": 5,
            "contentSha256": "2" * 64,
        }
    ]
    monkeypatch.setattr(
        environment_manifest,
        "_distribution_entries",
        lambda *, environment_root: distributions,
    )
    generated_trees = [
        {
            "id": "comtypes.gen",
            "fileCount": 1,
            "installedBytes": 56,
            "contentSha256": "3" * 64,
        }
    ]
    monkeypatch.setattr(
        environment_manifest,
        "_generated_tree_entries",
        lambda *, environment_root: generated_trees,
    )
    arguments = {
        "run_id": RUN_ID,
        "environment_name": "baseline",
        "wheelhouse": wheelhouse,
        "requirements": [requirement],
        "python_executable": Path(sys.executable),
    }
    first_payload = environment_manifest.build_manifest(**arguments)
    second_payload = environment_manifest.build_manifest(**arguments)
    assert first_payload == second_payload
    assert first_payload["runId"] == RUN_ID
    assert first_payload["environmentName"] == "baseline"
    serialized = json.dumps(first_payload, sort_keys=True)
    assert str(tmp_path) not in serialized
    assert str(Path(sys.executable).parent) not in serialized
    assert first_payload["wheelhouse"][0]["sha256"]
    assert first_payload["requirements"][0]["sha256"]
    assert first_payload["productDependenciesSha256"]
    assert all(entry["contentSha256"] for entry in first_payload["distributions"])
    assert all(entry["fileCount"] > 0 for entry in first_payload["distributions"])
    assert first_payload["generatedTrees"] == generated_trees


def test_generated_comtypes_tree_identity_detects_unrecorded_modules(
    tmp_path: Path,
) -> None:
    environment_root = tmp_path / "environment"
    generated_root = environment_root / "Lib" / "site-packages" / "comtypes" / "gen"
    generated_root.mkdir(parents=True)
    (generated_root / "__init__.py").write_text("# deterministic generated package\n", encoding="utf-8")
    pycache = generated_root / "__pycache__"
    pycache.mkdir()
    (pycache / "__init__.pyc").write_bytes(b"volatile bytecode")

    first = environment_manifest._generated_tree_identity(
        generated_root,
        tree_id="comtypes.gen",
        environment_root=environment_root.resolve(),
    )
    (generated_root / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
    second = environment_manifest._generated_tree_identity(
        generated_root,
        tree_id="comtypes.gen",
        environment_root=environment_root.resolve(),
    )

    assert first["fileCount"] == 1
    assert second["fileCount"] == 2
    assert first["contentSha256"] != second["contentSha256"]
