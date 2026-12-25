from __future__ import annotations

from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "python-full-suite.yml"
FFMPEG_SETUP = REPO_ROOT / ".github" / "actions" / "restore-ffmpeg-test-runtime" / "action.yml"
SETUP = REPO_ROOT / ".github" / "actions" / "setup-python-quality" / "action.yml"


def _workflow() -> tuple[str, dict[str, object]]:
    raw = WORKFLOW.read_text(encoding="utf-8")
    return raw, yaml.safe_load(raw)


def _pwsh_logical_commands(script: str) -> list[str]:
    commands: list[str] = []
    pending = ""
    for raw_line in script.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        continued = line.endswith("`")
        fragment = line[:-1].rstrip() if continued else line
        pending = " ".join(part for part in (pending, fragment) if part)
        if not continued:
            commands.append(" ".join(pending.split()))
            pending = ""
    assert not pending
    return commands


def test_python_test_constraints_resolve_every_direct_requirement_exactly() -> None:
    constraints = [
        Requirement(line)
        for line in (REPO_ROOT / "requirements-test-constraints.txt").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    constraint_names = [canonicalize_name(requirement.name) for requirement in constraints]
    assert len(constraint_names) == len(set(constraint_names))
    constraint_versions: dict[str, str] = {}
    for requirement in constraints:
        assert requirement.url is None
        assert requirement.marker is None
        specifiers = list(requirement.specifier)
        assert len(specifiers) == 1
        assert specifiers[0].operator == "=="
        assert "*" not in specifiers[0].version
        constraint_versions[canonicalize_name(requirement.name)] = specifiers[0].version

    direct_requirements = []
    for path in (
        "requirements-base.txt",
        "requirements-dev.txt",
        "requirements-test.txt",
    ):
        for line in (REPO_ROOT / path).read_text(encoding="utf-8").splitlines():
            if line and not line.startswith(("#", "-r ", "--find-links ", "--only-binary=")):
                direct_requirements.append(Requirement(line))

    assert {canonicalize_name(requirement.name) for requirement in direct_requirements}.issubset(constraint_versions)
    for requirement in direct_requirements:
        resolved = constraint_versions[canonicalize_name(requirement.name)]
        assert resolved in requirement.specifier, f"{requirement} conflicts with constraint {resolved}"


def test_all_python_quality_lanes_run_independently_and_remain_required() -> None:
    raw, workflow = _workflow()
    assert "workflow_call:" in raw
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets:" not in raw
    expected = {
        "python-full-suite-1": ("Python full suite (1/4)", 30),
        "python-full-suite-2": ("Python full suite (2/4)", 30),
        "python-full-suite-3": ("Python full suite (3/4)", 30),
        "python-full-suite-4": ("Python full suite (4/4)", 30),
        "python-real-browser": ("Python real-browser integration", 20),
        "python-typecheck": ("Python typecheck", 15),
    }
    assert set(workflow["jobs"]) == expected.keys()
    for job_id, (name, timeout) in expected.items():
        job = workflow["jobs"][job_id]
        assert job["name"] == name
        assert job["runs-on"] == "windows-latest"
        assert job["timeout-minutes"] == timeout
        assert not {"needs", "if", "continue-on-error", "container", "defaults"} & job.keys()
        assert job["steps"][0]["with"]["ref"] == "${{ github.sha }}"
        setup = job["steps"][1]
        assert setup["uses"] == "./.github/actions/setup-python-quality"
        assert setup["with"]["python-version"] == "3.15.3"
        assert setup["with"].get("publish-cache", "false") == ("true" if job_id == "python-full-suite-1" else "false")
        for step in job["steps"]:
            assert "continue-on-error" not in step
            if "if" in step:
                assert step["if"] == "always()"
                assert step["uses"] == "actions/upload-artifact@v7"


def test_pytest_lane_keeps_all_tests_and_file_isolation_without_browser_setup() -> None:
    _, workflow = _workflow()
    for shard_index in (1, 2, 3, 4):
        job = workflow["jobs"][f"python-full-suite-{shard_index}"]
        steps = {step["name"]: step for step in job["steps"]}
        assert _pwsh_logical_commands(steps[f"Run Python test suite shard {shard_index}/4"]["run"]) == [
            "New-Item -ItemType Directory -Force build\\test-results | Out-Null",
            (
                ".\\venv\\Scripts\\python.exe -m scripts.ci.shard_pytest_suite "
                "--python .\\venv\\Scripts\\python.exe "
                f"--shard-index {shard_index} --shard-count 4 --workers 4 "
                f"--junitxml build\\test-results\\python-full-suite-shard-{shard_index}.xml"
            ),
        ]
        assert all("setup-node" not in step.get("uses", "") for step in job["steps"])
        assert all("setup-frontend-deps" not in step.get("uses", "") for step in job["steps"])
        assert all("smoke_real_file_upload_browser" not in step.get("run", "") for step in job["steps"])

    shard1_steps = {step["name"]: step for step in workflow["jobs"]["python-full-suite-1"]["steps"]}
    host_profile = shard1_steps["Verify real Windows host profile serially"]
    assert host_profile["env"] == {"SCRIBER_RUN_HOST_PROFILE_SMOKE": "1"}
    assert _pwsh_logical_commands(host_profile["run"]) == [
        ".\\venv\\Scripts\\python.exe -m pytest -q "
        "tests/perf/test_windows_autoresearch_contract.py::test_profile_script_writes_profile_json "
        "--junitxml build/test-results/windows-host-profile.xml"
    ]
    assert list(shard1_steps).index("Run Python test suite shard 1/4") < list(shard1_steps).index(
        "Verify real Windows host profile serially"
    )
    upload1 = shard1_steps["Upload Python test results"]
    assert upload1["if"] == "always()"
    assert upload1["with"]["path"].splitlines() == [
        "build/test-results/python-full-suite-shard-1.xml",
        "build/test-results/windows-host-profile.xml",
    ]
    assert upload1["with"]["if-no-files-found"] == "warn"
    for shard_index in (2, 3, 4):
        shard_steps = {step["name"]: step for step in workflow["jobs"][f"python-full-suite-{shard_index}"]["steps"]}
        assert "Verify real Windows host profile serially" not in shard_steps
        upload = shard_steps["Upload Python test results"]
        assert upload["if"] == "always()"
        assert upload["with"]["path"] == f"build/test-results/python-full-suite-shard-{shard_index}.xml"
        assert upload["with"]["if-no-files-found"] == "warn"


def test_browser_lane_preserves_real_production_composition_and_own_artifact() -> None:
    _, workflow = _workflow()
    job = workflow["jobs"]["python-real-browser"]
    steps = {step["name"]: step for step in job["steps"]}
    frontend_deps = steps["Set up cached frontend dependencies for the real-browser File smoke"]
    browser_smoke = steps["Run real-browser File upload against production composition"]
    assert frontend_deps["uses"] == "./.github/actions/setup-frontend-deps"
    assert frontend_deps.get("with", {}).get("publish-cache", "false") == "false"
    assert browser_smoke["shell"] == "pwsh"
    assert "scripts\\smoke_real_file_upload_browser.py" in browser_smoke["run"]
    assert "build\\test-results\\real-file-browser-smoke.json" in browser_smoke["run"]
    assert all("pytest" not in step.get("run", "") for step in job["steps"])
    upload = steps["Upload browser integration result"]
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "build/test-results/real-file-browser-smoke.json"
    assert upload["with"]["name"].startswith("python-real-browser-")


def test_media_lanes_both_use_the_verified_locked_ffmpeg_runtime() -> None:
    _, workflow = _workflow()
    for job_id in (
        "python-full-suite-1",
        "python-full-suite-2",
        "python-full-suite-3",
        "python-full-suite-4",
        "python-real-browser",
    ):
        steps = {step["name"]: step for step in workflow["jobs"][job_id]["steps"]}
        restore = steps["Restore locked FFmpeg test runtime"]
        assert restore["uses"] == "./.github/actions/restore-ffmpeg-test-runtime"
        assert restore["with"] == {"github-token": "${{ github.token }}"}
        assert "if" not in restore

    action = yaml.safe_load(FFMPEG_SETUP.read_text(encoding="utf-8"))
    (restore,) = action["runs"]["steps"]
    assert restore["env"] == {"GH_TOKEN": "${{ inputs.github-token }}"}
    assert "scripts\\ffmpeg\\restore_profile_b_release_artifact.ps1" in restore["run"]
    assert "-Tag ffmpeg-profile-b-n7.0-v4" in restore["run"]
    assert "-AssetName scriber-ffmpeg-profile-b-n7.0-v4-Windows.zip" in restore["run"]
    assert "validate_ffmpeg_profile.py" in restore["run"]
    assert "throw" in restore["run"]
    assert "SCRIBER_MEDIA_TOOLS_DIR=" in restore["run"]
    assert "SCRIBER_FFMPEG_PATH=" not in restore["run"]
    assert "SCRIBER_FFPROBE_PATH=" not in restore["run"]


def test_typecheck_lane_retains_the_extended_python_tranche() -> None:
    _, workflow = _workflow()
    job = workflow["jobs"]["python-typecheck"]
    typecheck = job["steps"][-1]
    assert typecheck["shell"] == "pwsh"
    assert typecheck["run"].startswith(".\\venv\\Scripts\\python.exe -m mypy src\\api src\\core src\\runtime src\\data")
    assert "src\\native_overlay.py" in typecheck["run"]
    assert "src\\meeting_export.py" in typecheck["run"]
    assert all("npm " not in step.get("run", "") for step in job["steps"])


def test_quality_environment_cache_is_exact_validated_and_only_saved_from_main() -> None:
    action = yaml.safe_load(SETUP.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in action["runs"]["steps"]}
    setup = steps["Set up Python"]
    assert setup["uses"] == "./.github/actions/setup-windows-python"
    assert setup["with"]["publish-cache"] == "${{ inputs.publish-cache }}"
    assert setup["with"]["python-version"] == "${{ inputs.python-version }}"
    # The validated venv is the cache. A pip store is never saved, only looked up.
    assert "cache" not in setup["with"]
    restore = steps["Restore exact test environment"]
    save = steps["Save trusted test environment"]
    assert restore["uses"] == "actions/cache/restore@v6"
    assert "restore-keys" not in restore["with"]
    assert restore["with"] == save["with"]
    assert restore["with"]["path"] == "venv"
    assert save["uses"] == "actions/cache/save@v6"
    assert save["if"] == (
        "inputs.publish-cache == 'true' && github.repository == 'MyButtermilk/Scriber' "
        "&& github.event_name == 'push' && github.ref == 'refs/heads/main' && steps.cache.outputs.cache-hit != 'true'"
    )
    validate = steps["Validate or create isolated test environment"]
    assert "prepare_python_quality_environment.py prepare" in validate["run"]
    assert "if" not in validate
    assert list(steps).index("Validate or create isolated test environment") < list(steps).index(
        "Save trusted test environment"
    )
