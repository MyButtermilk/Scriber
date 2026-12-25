"""Exercise the actual tool-cache guard with an isolated, non-executable fixture."""

import hashlib
import json
import shutil
from pathlib import Path

import yaml
from script_cases import ScriptCase, run_script_cases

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


def test_windows_toolcache_checks_locked_files_and_recovers_from_a_damaged_tree(tmp_path: Path) -> None:
    script = Path("scripts/ci/windows_python_toolcache.ps1")
    lock_path = Path("packaging/cpython-windows-runtime-input-lock-v1.json")
    lock = json.loads((ROOT / lock_path).read_text(encoding="utf-8"))
    version = lock["target"]["pythonVersion"]
    (tmp_path / script.parent).mkdir(parents=True)
    (tmp_path / lock_path.parent).mkdir()
    shutil.copyfile(ROOT / script, tmp_path / script)
    files = {}
    for pin in lock["officialRuntimes"]["O"]["lockedInstalledFiles"]:
        data = pin["relativePath"].encode()
        files[pin["relativePath"]] = data
        pin.update(sizeBytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    (tmp_path / lock_path).write_text(json.dumps(lock), encoding="utf-8")

    def install(name: str) -> tuple[Path, Path]:
        tools = tmp_path / name
        slot = tools / "Python" / version
        (slot / "x64/Lib").mkdir(parents=True)
        (slot / "x64.complete").touch()
        for file, data in files.items():
            (slot / "x64" / file).write_bytes(data)
        (slot / "x64/Lib/os.py").write_bytes(b"original")
        return tools, slot

    def invoke(*steps: tuple[str, Path, bool]) -> list[dict[str, str]]:
        """Run (mode, tool directory, expected success) steps in one process."""
        cases = []
        for index, (mode, tools, _valid) in enumerate(steps):
            output = tmp_path / f"github-output-{index}"
            output.write_text("", encoding="utf-8")
            environment = {
                "RUNNER_TOOL_CACHE": str(tools),
                "RUNNER_OS": "Windows",
                "RUNNER_ARCH": "X64",
                "GITHUB_OUTPUT": str(output),
                "pythonLocation": str(tools / "Python" / version / "x64"),
                "EXACT_HIT": "true",
            }
            cases.append(ScriptCase(tmp_path / script, {"Mode": mode, "Version": version}, environment))
        for (_mode, _tools, valid), result in zip(steps, run_script_cases(tmp_path, cases, shell="pwsh"), strict=True):
            assert result.failed != valid, result.output
        return [
            dict(
                line.split("=", 1)
                for line in Path(case.environment["GITHUB_OUTPUT"]).read_text("utf-8-sig").splitlines()
            )
            for case in cases
        ]

    empty = tmp_path / "empty tools"
    empty.mkdir()
    damaged, damaged_slot = install("damaged tools")
    dll = damaged_slot / "x64/python3.dll"
    dll.write_bytes(b"X" * len(files[dll.name]))
    tools, slot = install("hosted tools")
    plan, _rejected, _sealed, reuse, restored = invoke(
        ("Plan", empty, True),
        ("Seal", damaged, False),
        ("Seal", tools, True),
        ("Plan", tools, True),
        ("Restore", tools, True),
    )
    assert plan["source"] == "install" and Path(plan["path"]) == empty / "Python" / version
    assert not (damaged_slot / "scriber-tree.sha256").exists()
    assert reuse == {"source": "image"}
    assert restored == {"source": "cache"}

    unrelated = tools / "Python" / "other-version"
    unrelated.mkdir()
    (slot / "x64/Lib/os.py").write_bytes(b"modified")
    assert "source" not in invoke(("Restore", tools, True))[0]
    assert not slot.exists() and unrelated.is_dir()
