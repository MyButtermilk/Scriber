"""Run checked-in scripts without paying one process start per case."""

from __future__ import annotations

import contextlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class ScriptCase:
    script: Path
    parameters: dict[str, object] = field(default_factory=dict)
    environment: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ScriptResult:
    failed: bool
    output: str


def run_script_cases(work: Path, cases: list[ScriptCase], *, shell: str = "powershell.exe") -> list[ScriptResult]:
    """Use this only for scripts whose native commands write nothing to stderr."""
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is unavailable")
    cases_path, results_path = work / "script-cases.json", work / "script-results.json"
    cases_path.write_text(
        json.dumps(
            [
                {"script": str(case.script), "parameters": case.parameters, "environment": case.environment}
                for case in cases
            ]
        ),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "tests/fixtures/run_script_cases.ps1"),
            "-CasesPath",
            str(cases_path),
            "-ResultsPath",
            str(results_path),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return [ScriptResult(**item) for item in json.loads(results_path.read_text(encoding="utf-8"))]


def run_python_script(script: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a script's command line in this process, with its real entry point."""
    stdout, stderr = io.StringIO(), io.StringIO()
    returncode = 0
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", [str(script), *args])
        patch.syspath_prepend(str(script.parent))
        patch.chdir(REPO_ROOT)
        for name, value in (env or {}).items():
            patch.setitem(os.environ, name, value)
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                runpy.run_path(str(script), run_name="__main__")
            except SystemExit as exc:
                if isinstance(exc.code, str):
                    print(exc.code, file=sys.stderr)
                returncode = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
    return subprocess.CompletedProcess([str(script), *args], returncode, stdout.getvalue(), stderr.getvalue())
