from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.resolve_official_release import (
    read_source_version,
    resolve_official_release,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "resolve_official_release.py"
SHA = "1" * 40


def test_only_exact_main_push_tag_and_source_version_is_official(tmp_path: Path) -> None:
    version_file = tmp_path / "version.py"
    version_file.write_text('__version__ = "1.2.3"\n', encoding="utf-8")

    decision = resolve_official_release(
        event_name="push",
        ref="refs/tags/v1.2.3",
        ref_type="tag",
        github_sha=SHA,
        main_sha=SHA,
        source_version=read_source_version(version_file),
    )

    assert decision["officialRelease"] is True
    assert decision["releaseTag"] == "v1.2.3"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_name", "workflow_dispatch"),
        ("ref", "refs/tags/v1.2"),
        ("ref", "refs/tags/v1.2.3-rc.1"),
        ("ref", "refs/heads/main"),
        ("ref_type", "branch"),
        ("github_sha", "2" * 40),
        ("source_version", "1.2.4"),
    ],
)
def test_any_failed_invariant_denies_official_release(field: str, value: str) -> None:
    arguments = {
        "event_name": "push",
        "ref": "refs/tags/v1.2.3",
        "ref_type": "tag",
        "github_sha": SHA,
        "main_sha": SHA,
        "source_version": "1.2.3",
    }
    arguments[field] = value
    assert resolve_official_release(**arguments)["officialRelease"] is False


def test_invalid_automatic_tag_fails_closed(tmp_path: Path) -> None:
    version_file = tmp_path / "version.py"
    version_file.write_text('__version__ = "1.2.4"\n', encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--event-name",
            "push",
            "--ref",
            "refs/tags/v1.2.3",
            "--ref-type",
            "tag",
            "--github-sha",
            SHA,
            "--main-sha",
            SHA,
            "--version-file",
            str(version_file),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 1
    assert "sourceVersionMatchesTag" in completed.stderr


def test_main_fetches_main_sha_via_repo_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.ci.resolve_official_release as module
    import scripts.ci.wait_release_quality_gates as quality_gates

    version_file = tmp_path / "version.py"
    version_file.write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    github_output = tmp_path / "github_output.txt"
    called: list[str] = []

    def fake_gh_json(endpoint: str, timeout: float) -> dict[str, object]:
        called.append(endpoint)
        assert timeout > 0
        return {"sha": SHA}

    monkeypatch.setattr(quality_gates, "gh_json", fake_gh_json)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "resolve_official_release.py",
            "--event-name",
            "push",
            "--ref",
            "refs/tags/v1.2.3",
            "--ref-type",
            "tag",
            "--github-sha",
            SHA,
            "--repo",
            "MyButtermilk/Scriber",
            "--version-file",
            str(version_file),
            "--github-output",
            str(github_output),
        ],
    )
    rc = module.main()
    assert rc == 0
    assert called == ["repos/MyButtermilk/Scriber/commits/main"]
    output_text = github_output.read_text(encoding="utf-8")
    assert "official-release=true" in output_text
    assert "release-tag=v1.2.3" in output_text
