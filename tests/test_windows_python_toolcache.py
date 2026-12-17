"""Exercise the actual tool-cache guard with an isolated, non-executable fixture."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_python_restore_is_checked_before_setup_and_only_main_can_seal() -> None:
    action = yaml.safe_load((ROOT / ".github/actions/setup-windows-python/action.yml").read_text(encoding="utf-8"))
    steps = action["runs"]["steps"]
    by_id = {s["id"]: s for s in steps if "id" in s}
    restore, check, python, seal = (by_id[name] for name in ("restore", "restore-check", "python", "seal"))
    save = next(s for s in steps if s.get("uses") == "actions/cache/save@v6")
    assert restore["with"] == save["with"]
    assert "restore-keys" not in restore["with"]
    assert steps.index(restore) < steps.index(check) < steps.index(python) < steps.index(seal) < steps.index(save)
    assert check["if"] == restore["if"] == "steps.plan.outputs.source == 'install'"
    assert python["uses"] == "actions/setup-python@v6"
    assert python["with"]["python-version"] == "${{ inputs.python-version }}"
    assert action["outputs"]["python-version"]["value"] == "${{ steps.python.outputs.python-version }}"
    assert action["inputs"]["publish-cache"]["default"] == "false"
    for gate in (
        "inputs.publish-cache == 'true'",
        "github.repository == 'MyButtermilk/Scriber'",
        "github.event_name == 'push'",
        "github.ref == 'refs/heads/main'",
    ):
        assert gate in seal["if"]
    assert save["if"] == "steps.seal.outcome == 'success'"


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 required")
def test_windows_toolcache_checks_locked_files_and_recovers_from_a_damaged_tree(tmp_path: Path) -> None:
    script = Path("scripts/ci/windows_python_toolcache.ps1")
    lock_path = Path("packaging/cpython-windows-runtime-input-lock-v1.json")
    lock = json.loads((ROOT / lock_path).read_text(encoding="utf-8"))
    version = lock["target"]["pythonVersion"]
    tools = tmp_path / "hosted tools"
    slot = tools / "Python" / version
    python = slot / "x64"
    output = tmp_path / "github-output"
    tools.mkdir()
    (tmp_path / script.parent).mkdir(parents=True)
    (tmp_path / lock_path.parent).mkdir()
    shutil.copyfile(ROOT / script, tmp_path / script)
    files = {}
    for pin in lock["officialRuntimes"]["O"]["lockedInstalledFiles"]:
        data = pin["relativePath"].encode()
        files[pin["relativePath"]] = data
        pin.update(sizeBytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    (tmp_path / lock_path).write_text(json.dumps(lock), encoding="utf-8")

    def invoke(mode: str, *, valid: bool = True) -> dict[str, str]:
        output.write_text("", encoding="utf-8")
        env = dict(
            os.environ,
            RUNNER_TOOL_CACHE=str(tools),
            RUNNER_OS="Windows",
            RUNNER_ARCH="X64",
            GITHUB_OUTPUT=str(output),
            pythonLocation=str(python),
            EXACT_HIT="true",
        )
        result = subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(tmp_path / script),
                "-Mode",
                mode,
                "-Version",
                version,
            ],
            env=env,
            capture_output=True,
            timeout=30,
        )
        assert (result.returncode == 0) == valid, result.stderr
        return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8-sig").splitlines())

    plan = invoke("Plan")
    assert plan["source"] == "install" and Path(plan["path"]) == slot
    python.mkdir(parents=True)
    (slot / "x64.complete").touch()
    for name, data in files.items():
        (python / name).write_bytes(data)
    dll = python / "python3.dll"
    dll.write_bytes(b"X" * len(files[dll.name]))
    invoke("Seal", valid=False)
    assert not (slot / "scriber-tree.sha256").exists()
    dll.write_bytes(files[dll.name])
    library = python / "Lib" / "os.py"
    library.parent.mkdir()
    library.write_bytes(b"original")
    invoke("Seal")
    assert invoke("Plan") == {"source": "image"}
    assert invoke("Restore") == {"source": "cache"}
    unrelated = tools / "Python" / "other-version"
    unrelated.mkdir()
    library.write_bytes(b"modified")
    assert "source" not in invoke("Restore")
    assert not slot.exists() and unrelated.is_dir()
