from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_installed_transcription_workflow_smoke_redacts_secrets_and_urls() -> None:
    script = (REPO_ROOT / "scripts" / "smoke_installed_transcription_workflows.py").read_text(encoding="utf-8")

    assert "SCRIBER_SMOKE_SESSION_TOKEN" in script
    assert '--token"' not in script
    assert '"youtubeUrl"' not in script
    assert '"sourceUrl"' not in script
    assert '"dataDir": runtime.get' not in script


def test_media_preparation_smoke_script_writes_artifact(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not available on PATH")

    output_path = tmp_path / "media-preparation-smoke.json"
    cmd = [
        sys.executable,
        "scripts/smoke_media_preparation.py",
        "--output",
        str(output_path),
    ]
    if shutil.which("ffprobe"):
        cmd.append("--require-ffprobe")

    result = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        timeout=90,
    )

    assert result.returncode == 0, result.stderr
    assert output_path.exists()

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["apiVersion"] == "1"
    assert payload["ok"] is True
    assert payload["summary"]["failedChecks"] == 0
    assert payload["summary"]["passedChecks"] >= 4

    checks = {check["name"]: check for check in payload["checks"]}
    assert checks["file_upload_compression"]["ok"] is True
    assert checks["video_upload_audio_extraction"]["ok"] is True
    assert checks["youtube_post_download_normalization"]["ok"] is True
    assert checks["azure_mai_audio_preparation"]["ok"] is True
    assert checks["file_upload_compression"]["output"]["suffix"] == ".webm"
    assert checks["azure_mai_audio_preparation"]["prepared"]["suffix"] == ".mp3"
    assert checks["azure_mai_audio_preparation"]["prepared"]["contentType"] == "audio/mpeg"
