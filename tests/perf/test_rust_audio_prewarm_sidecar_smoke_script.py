from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import smoke_rust_audio_prewarm_sidecar
from scripts.smoke_rust_audio_prewarm_sidecar import validate_prewarm_metrics


def test_rust_audio_prewarm_sidecar_smoke_plan_only_writes_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "rust-audio-prewarm-sidecar-plan.json"
    exit_code = smoke_rust_audio_prewarm_sidecar.main(
        [
            "--plan-only",
            "--output",
            str(output),
        ]
    )

    assert exit_code == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    written_payload = json.loads(output.read_text(encoding="utf-8"))

    assert stdout_payload == written_payload
    assert stdout_payload["apiVersion"] == "1"
    assert stdout_payload["ok"] is True
    assert stdout_payload["planOnly"] is True
    assert stdout_payload["mode"] == "synthetic"
    assert stdout_payload["requested"]["prebufferMs"] == 400


def test_rust_audio_prewarm_validation_accepts_consistent_stop_health() -> None:
    errors = validate_prewarm_metrics(
        {
            "start": {
                "prewarmId": "prewarm-1",
                "prebufferFrameTarget": 4,
            },
            "stop": {
                "stopped": True,
                "prewarmId": "prewarm-1",
                "prewarmError": None,
                "totalBlocksObserved": 8,
                "totalAudioFramesObserved": 1280,
                "bufferedBlocks": 4,
                "bufferedAudioFrames": 640,
            },
        },
        require_prebuffer=True,
    )

    assert errors == []


def test_rust_audio_prewarm_validation_rejects_missing_buffer_when_required() -> None:
    errors = validate_prewarm_metrics(
        {
            "start": {
                "prewarmId": "prewarm-1",
                "prebufferFrameTarget": 4,
            },
            "stop": {
                "stopped": True,
                "prewarmId": "prewarm-1",
                "prewarmError": None,
                "totalBlocksObserved": 8,
                "totalAudioFramesObserved": 1280,
                "bufferedBlocks": 0,
                "bufferedAudioFrames": 0,
            },
        },
        require_prebuffer=True,
    )

    assert "bufferedBlocks must be positive when prebufferMs is requested" in errors
    assert "bufferedAudioFrames must be positive when prebufferMs is requested" in errors
