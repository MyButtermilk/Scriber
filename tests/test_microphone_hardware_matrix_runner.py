from __future__ import annotations

import json
from pathlib import Path

import pytest
from script_cases import ScriptCase, ScriptResult, run_script_cases

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_microphone_hardware_matrix.ps1"
LABELS = {
    "UsbLabel": "USB Mic",
    "DockLabel": "Dock Mic",
    "BluetoothLabel": "Bluetooth Headset",
    "FavoriteLabel": "Favorite Mic",
}


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, ScriptResult]]:
    root = tmp_path_factory.mktemp("microphone-matrix")
    parameters: dict[str, dict[str, object]] = {
        "redacted": {"PlanOnly": True, **LABELS, "Token": "real-session-token"},
        "rust-inventory": {"PlanOnly": True, **LABELS, "RequireRustEndpointInventory": True},
        "refresh-evidence": {"PlanOnly": True, **LABELS, "RequireDeviceRefreshEvidence": True},
        "forced-refresh": {"PlanOnly": True, **LABELS, "ForceRefreshEachPoll": True},
        "missing-labels": {"PlanOnly": True},
        "real-run-without-labels": {},
    }
    results = run_script_cases(
        root,
        [ScriptCase(RUNNER_SCRIPT, {**values, "OutputDir": str(root / name)}) for name, values in parameters.items()],
    )
    return {name: (root / name, result) for name, result in zip(parameters, results, strict=True)}


def _plan(run: tuple[Path, ScriptResult]) -> dict:
    assert not run[1].failed, run[1].output
    return json.loads(run[1].output)


def test_microphone_matrix_runner_plan_only_writes_redacted_plan(runs) -> None:
    directory, result = runs["redacted"]
    payload = _plan(runs["redacted"])
    plan_path = directory / "microphone-hardware-matrix-runner-plan.json"
    assert not plan_path.read_bytes().startswith(b"\xef\xbb\xbf")
    written = json.loads(plan_path.read_text(encoding="utf-8"))
    scenarios = [entry["scenario"] for entry in payload["scenarios"]]
    assert scenarios == [
        "usb-add",
        "usb-remove",
        "dock-disconnect",
        "dock-connect",
        "bluetooth-add",
        "bluetooth-remove",
        "default-mic-change",
        "favorite-fallback",
    ]
    assert payload["ok"] is True
    assert payload["planOnly"] is True
    assert payload["readyForPhysicalRun"] is True
    assert payload["forceRefreshEachPoll"] is False
    assert payload["requireRustEndpointInventory"] is False
    assert payload["requireDeviceRefreshEvidence"] is False
    assert payload["missingLabelParameters"] == []
    assert "validate_microphone_hardware_matrix.py" in payload["validationCommand"]
    assert "--force-refresh-each-poll" not in result.output
    assert "real-session-token" not in result.output
    assert any("<session token>" in entry["command"] for entry in payload["scenarios"])
    assert written == payload


def test_microphone_matrix_runner_plan_only_can_require_rust_endpoint_inventory(runs) -> None:
    payload = _plan(runs["rust-inventory"])
    assert payload["requireRustEndpointInventory"] is True
    assert "--require-rust-endpoint-inventory" in payload["validationCommand"]


def test_microphone_matrix_runner_plan_only_can_require_device_refresh_evidence(runs) -> None:
    payload = _plan(runs["refresh-evidence"])
    assert payload["requireDeviceRefreshEvidence"] is True
    assert "--require-device-refresh-evidence" in payload["validationCommand"]


def test_microphone_matrix_runner_plan_only_can_use_legacy_forced_refresh(runs) -> None:
    payload = _plan(runs["forced-refresh"])
    assert payload["forceRefreshEachPoll"] is True
    assert any("--force-refresh-each-poll" in entry["command"] for entry in payload["scenarios"])


def test_microphone_matrix_runner_plan_only_reports_missing_labels(runs) -> None:
    payload = _plan(runs["missing-labels"])
    assert payload["ok"] is True
    assert payload["planOnly"] is True
    assert payload["readyForPhysicalRun"] is False
    assert payload["missingLabelParameters"] == list(LABELS)
    usb_add = next(entry for entry in payload["scenarios"] if entry["scenario"] == "usb-add")
    assert "<UsbLabel>" in usb_add["command"]
    assert '--expect-added ""' not in usb_add["command"]


def test_microphone_matrix_runner_requires_labels_before_backend_access(runs) -> None:
    _directory, result = runs["real-run-without-labels"]

    assert result.failed
    assert "Missing -UsbLabel" in result.output


def test_microphone_matrix_runner_wires_smoke_and_validation_scripts() -> None:
    script = RUNNER_SCRIPT.read_text(encoding="utf-8")

    assert "scripts\\smoke_microphone_hardware_matrix.py" in script
    assert "scripts\\validate_microphone_hardware_matrix.py" in script
    assert "microphone-hardware-matrix-validation.json" in script
    assert "microphone-hardware-matrix-runner-plan.json" in script
    for scenario in [
        "usb-add",
        "usb-remove",
        "dock-disconnect",
        "dock-connect",
        "bluetooth-add",
        "bluetooth-remove",
        "default-mic-change",
        "favorite-fallback",
    ]:
        assert scenario in script
