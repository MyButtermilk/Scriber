from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

import pytest
from script_cases import ScriptCase, ScriptResult, run_script_cases

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_recording_hot_path_comparison.ps1"


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("hot-path")
    env_file = root / "provider.env"
    env_file.write_text("SONIOX_API_KEY=do-not-log\n", encoding="utf-8")
    # The runner accepts output directories inside the repository only.
    output = REPO_ROOT / "tmp" / f"pytest-hot-path-{uuid.uuid4().hex}"
    parameters: dict[str, dict[str, object]] = {
        "soniox": {
            "PlanOnly": True,
            "RecordingHotPathIterations": 2,
            "RecordingHotPathSeconds": 3,
            "MaxAudioOwnedP95RegressionMs": 75,
            "RecordingHotPathSpeechPrompt": "Scriber comparison evidence",
            "RecordingHotPathEnvFile": str(env_file),
            "RecordingHotPathDefaultStt": "soniox",
            "RecordingHotPathSonioxMode": "realtime",
            "RustAlwaysOnMic": True,
        },
        "synthetic": {"PlanOnly": True, "RustCaptureMode": "synthetic"},
        "real-run-without-always-on": {},
    }
    try:
        results = run_script_cases(
            root,
            [
                ScriptCase(RUNNER_SCRIPT, {**values, "OutputDir": str(output / name)})
                for name, values in parameters.items()
            ],
        )
        yield env_file, dict(zip(parameters, results, strict=True))
    finally:
        shutil.rmtree(output, ignore_errors=True)


def test_recording_hot_path_comparison_runner_plan_only_wires_python_and_rust_runs(runs) -> None:
    env_file, results = runs
    result: ScriptResult = results["soniox"]

    assert not result.failed, result.output
    assert "do-not-log" not in result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["planOnly"] is True
    assert payload["rustCaptureMode"] == "wasapi"
    assert payload["rustAlwaysOnMic"] is True
    assert payload["rustAlwaysOnMicRequired"] is True
    assert payload["rustPrewarmAdoptionRequired"] is True
    assert payload["pythonHotPathReport"].endswith("python-recording-hot-path-baseline-recording-hot-path-1.json")
    assert payload["rustHotPathReport"].endswith("rust-recording-hot-path-baseline-recording-hot-path-1.json")
    assert payload["comparisonOutput"].endswith("recording-hot-path-python-rust-comparison.json")
    assert payload["providerConfig"]["envFile"] == str(env_file)
    assert payload["providerConfig"]["defaultStt"] == "soniox"
    assert payload["providerConfig"]["sonioxMode"] == "realtime"

    commands = {entry["name"]: entry for entry in payload["commands"]}
    assert set(commands) == {
        "pythonRecordingHotPath",
        "rustRecordingHotPath",
        "comparisonValidation",
    }

    python_command = commands["pythonRecordingHotPath"]["command"]
    rust_command = commands["rustRecordingHotPath"]["command"]
    comparison_command = commands["comparisonValidation"]["command"]

    assert commands["pythonRecordingHotPath"]["environment"]["SCRIBER_AUDIO_ENGINE"] == "python"
    assert commands["rustRecordingHotPath"]["environment"]["SCRIBER_AUDIO_ENGINE"] == "rust-wasapi"
    assert commands["rustRecordingHotPath"]["environment"]["SCRIBER_RUST_AUDIO_WASAPI_CAPTURE"] == "1"
    assert commands["rustRecordingHotPath"]["environment"]["SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE"] == ""
    assert commands["rustRecordingHotPath"]["environment"]["SCRIBER_MIC_ALWAYS_ON"] == "1"

    assert "measure_hybrid_baseline.ps1" in python_command
    assert "measure_hybrid_baseline.ps1" in rust_command
    assert "-RecordHotPathSamples" in python_command
    assert "-RecordHotPathSamples" in rust_command
    assert "-RecordingHotPathIterations 2" in python_command
    assert "-RecordingHotPathSeconds 3" in python_command
    assert "-RequireRecordingHotPathProviderTranscript" in python_command
    assert "-RequireRecordingHotPathProviderTranscript" in rust_command
    assert "-RequireRecordingHotPathRustAudio" not in python_command
    assert "-RequireRecordingHotPathRustAudio" in rust_command
    assert "-SkipUploadExportBenchmark" in python_command
    assert "-SkipWsBenchmark" in python_command
    assert "-SkipHistoryScrollBenchmark" in python_command
    assert "validate_recording_hot_path_comparison.py" in comparison_command
    assert "--python-report" in comparison_command
    assert "--rust-report" in comparison_command
    assert "--min-samples-per-report 2" in comparison_command
    assert "--max-audio-owned-p95-regression-ms 75" in comparison_command
    assert "--output" in comparison_command


def test_recording_hot_path_comparison_runner_plan_only_can_select_synthetic_capture(runs) -> None:
    result = runs[1]["synthetic"]

    assert not result.failed, result.output
    payload = json.loads(result.output)
    commands = {entry["name"]: entry for entry in payload["commands"]}
    assert "-RecordingHotPathIterations 3" in commands["pythonRecordingHotPath"]["command"]
    assert "--min-samples-per-report 3" in commands["comparisonValidation"]["command"]
    assert "--max-audio-owned-p95-regression-ms 50" in commands["comparisonValidation"]["command"]
    rust_env = next(entry for entry in payload["commands"] if entry["name"] == "rustRecordingHotPath")["environment"]
    assert rust_env["SCRIBER_RUST_AUDIO_WASAPI_CAPTURE"] == ""
    assert rust_env["SCRIBER_RUST_AUDIO_SYNTHETIC_CAPTURE"] == "1"


def test_recording_hot_path_comparison_runner_rejects_actual_run_without_always_on(runs) -> None:
    result = runs[1]["real-run-without-always-on"]

    assert result.failed
    assert "requires -RustAlwaysOnMic" in result.output
