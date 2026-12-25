from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from script_cases import ScriptCase, ScriptResult, run_script_cases

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "prune_local_dev_workspace.ps1"
MODEL = "sherpa-onnx-parakeet-primeline-de-int8/encoder.int8.onnx"
EXACT_FILES = {
    "build/obsolete-runtime/payload.bin": b"selected",
    "build/current-runtime/payload.bin": b"preserved",
    "tmp/must-stay.bin": b"also-preserved",
}


def _fake_scriber_workspace(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "AGENTS.md").write_text("# fixture\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "web_api.py").write_text("# fixture\n", encoding="utf-8")
    (root / "Frontend" / "src-tauri").mkdir(parents=True)
    (root / "Frontend" / "src-tauri" / "tauri.conf.json").write_text('{"productName":"Scriber"}\n', encoding="utf-8")
    fixture_script = root / "scripts" / SCRIPT.name
    shutil.copyfile(SCRIPT, fixture_script)
    return fixture_script


@pytest.fixture(scope="module")
def prune(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, ScriptResult]]:
    """Run every independent workspace in one PowerShell process."""
    _winapi = pytest.importorskip("_winapi")
    root = tmp_path_factory.mktemp("prune")
    arguments: dict[str, dict[str, object]] = {
        "default": {},
        "model-default": {},
        "model-opted-in": {"IncludeUnusedLocalModels": True},
        "exact": {"ExactRelativePath": r"build\obsolete-runtime"},
        "exact-execute": {"ExactRelativePath": r"build\obsolete-runtime", "Execute": True},
        "traversal": {"ExactRelativePath": r"..\outside"},
        "self": {"ExactRelativePath": "."},
        "absolute": {"ExactRelativePath": r"C:\outside"},
        "nested-link": {},
        "linked-root": {},
    }
    files = {
        "default": {"tmp/nested/payload.bin": b"rebuildable"},
        "model-default": {MODEL: b"reproducible-model-fixture"},
        "model-opted-in": {MODEL: b"reproducible-model-fixture"},
        "exact": EXACT_FILES,
        "exact-execute": EXACT_FILES,
        "nested-link": {"tmp/local.bin": b"local"},
    }
    links = {"nested-link": "tmp/outside-link", "linked-root": "build"}
    cases = []
    for name, parameters in arguments.items():
        workspace = root / name / "Scriber"
        cases.append(ScriptCase(_fake_scriber_workspace(workspace), parameters))
        for relative, content in files.get(name, {}).items():
            path = workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        if link := links.get(name):
            outside = root / name / "outside"
            outside.mkdir()
            (outside / "payload.bin").write_bytes(b"outside-payload")
            # Junctions need neither privileges nor a mklink process.
            _winapi.CreateJunction(str(outside), str(workspace / link))
    results = run_script_cases(root, cases)
    return {name: (root / name / "Scriber", result) for name, result in zip(arguments, results, strict=True)}


def test_workspace_prune_is_dry_run_by_default(prune) -> None:
    workspace, result = prune["default"]

    assert not result.failed, result.output
    report = json.loads(result.output)
    assert report["mode"] == "dry_run"
    assert report["bytesRemoved"] == 0
    assert report["targetCount"] == 1
    assert report["targets"][0]["bytes"] == len(b"rebuildable")
    assert report["targets"][0]["action"] == "would_remove"
    assert (workspace / "tmp/nested/payload.bin").read_bytes() == b"rebuildable"


def test_workspace_prune_dry_run_never_follows_nested_reparse_points(prune) -> None:
    workspace, result = prune["nested-link"]

    assert not result.failed, result.output
    report = json.loads(result.output)
    assert report["targets"][0]["bytes"] == len(b"local")
    assert (workspace.parent / "outside/payload.bin").read_bytes() == b"outside-payload"
    assert (workspace / "tmp/outside-link").is_junction()


def test_workspace_prune_refuses_a_reparse_point_build_root(prune) -> None:
    workspace, result = prune["linked-root"]

    assert result.failed
    assert "Refusing to traverse a reparse point" in result.output
    assert (workspace.parent / "outside/payload.bin").read_bytes() == b"outside-payload"


def test_unused_repository_local_model_is_explicitly_opt_in(prune) -> None:
    _workspace, default_result = prune["model-default"]
    workspace, opted_in_result = prune["model-opted-in"]

    assert not default_result.failed, default_result.output
    assert json.loads(default_result.output)["targetCount"] == 0
    assert not opted_in_result.failed, opted_in_result.output
    opted_in_report = json.loads(opted_in_result.output)
    assert opted_in_report["includeUnusedLocalModels"] is True
    assert opted_in_report["targetCount"] == 1
    assert opted_in_report["targets"][0]["bytes"] == len(b"reproducible-model-fixture")
    assert (workspace / MODEL).read_bytes() == b"reproducible-model-fixture"


def test_exact_mode_selects_only_requested_workspace_roots(prune) -> None:
    workspace, result = prune["exact"]

    assert not result.failed, result.output
    report = json.loads(result.output)
    assert report["exactMode"] is True
    assert report["targetCount"] == 1
    assert Path(report["targets"][0]["path"]) == workspace / "build/obsolete-runtime"
    assert report["targets"][0]["bytes"] == len(b"selected")
    for relative, content in EXACT_FILES.items():
        assert (workspace / relative).read_bytes() == content


@pytest.mark.parametrize("case", ["traversal", "self", "absolute"])
def test_exact_mode_rejects_absolute_and_traversal_paths(prune, case: str) -> None:
    _workspace, result = prune[case]

    assert result.failed
    assert "Exact prune paths" in result.output


def test_exact_execute_removes_only_the_selected_root(prune) -> None:
    workspace, result = prune["exact-execute"]

    assert not result.failed, result.output
    report = json.loads(result.output)
    assert report["mode"] == "execute"
    assert report["exactMode"] is True
    assert report["targetCount"] == 1
    assert report["bytesRemoved"] == len(b"selected")
    assert not (workspace / "build/obsolete-runtime").exists()
    assert (workspace / "build/current-runtime/payload.bin").read_bytes() == b"preserved"
    assert (workspace / "tmp/must-stay.bin").read_bytes() == b"also-preserved"


def test_workspace_prune_has_no_recursive_delete_primitive() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "function Remove-SafeWorkspaceTree" in source
    assert "function Remove-WorkspaceReparsePoint" in source
    assert "Assert-ScriberWorkspace -WorkspaceRoot $repoRoot" in source
    assert "Get-ChildItem -LiteralPath $target -Recurse" not in source
    assert "Remove-Item -LiteralPath $target -Recurse" not in source
    assert "[System.IO.Directory]::Delete($safeDirectory, $false)" in source
    assert '"dist\\tauri-sidecar"' in source
    assert '\n    "dist",' not in source
    assert '"Frontend\\tmp"' not in source
    assert "if ($IncludeUnusedLocalModels)" in source
    assert "[string[]]$ExactRelativePath = @()" in source
    assert "if ($ExactRelativePath.Count -gt 0)" in source
