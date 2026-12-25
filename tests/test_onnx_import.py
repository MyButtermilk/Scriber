from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType

import pytest

from src import onnx_stt
from src.runtime import onnx_import

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def unloaded(monkeypatch):
    """Pretend that ONNX Runtime is not loaded and record what the loader does."""

    calls: list[str] = []
    runtime = ModuleType("onnxruntime")

    def import_module(name):
        calls.append(f"import {name}")
        monkeypatch.setitem(sys.modules, name, runtime)
        return runtime

    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    monkeypatch.setattr(onnx_import.sys, "platform", "win32")
    monkeypatch.setattr(onnx_import.importlib, "import_module", import_module)
    monkeypatch.setattr(onnx_import, "_wake_graphics_adapters", lambda: calls.append("wake"))
    return calls, runtime


def test_graphics_adapters_are_awake_before_the_import(unloaded):
    calls, runtime = unloaded

    assert onnx_import.load_onnxruntime() is runtime
    assert calls == ["wake", "import onnxruntime"]


def test_a_loaded_runtime_needs_no_second_wake(unloaded):
    calls, _runtime = unloaded
    onnx_import.load_onnxruntime()
    calls.clear()

    onnx_import.load_onnxruntime()

    assert "wake" not in calls


def test_a_failing_wake_does_not_prevent_the_import(unloaded, monkeypatch):
    _calls, runtime = unloaded

    def fail():
        raise OSError("dxgi.dll is missing")

    monkeypatch.setattr(onnx_import, "_wake_graphics_adapters", fail)

    assert onnx_import.load_onnxruntime() is runtime


def test_concurrent_callers_wake_the_adapters_once(unloaded):
    calls, _runtime = unloaded
    threads = [threading.Thread(target=onnx_import.load_onnxruntime) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert calls.count("wake") == 1


@pytest.mark.skipif(sys.platform != "win32", reason="DXGI exists on Windows only")
def test_the_real_wake_leaves_onnxruntime_usable():
    # A wrong COM call would crash the process, so it runs in its own.
    code = (
        "from src.runtime import onnx_import as o; o._wake_graphics_adapters(); o._wake_graphics_adapters();"
        "print(o.load_onnxruntime().get_available_providers())"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert "CPUExecutionProvider" in result.stdout


def test_the_availability_check_does_not_load_the_runtime():
    code = (
        "import sys; from src.onnx_stt import is_onnx_available as a;"
        "print(a(), any(n in sys.modules for n in ('onnxruntime', 'onnx_asr')))"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == "False"


@pytest.mark.parametrize("missing", ["onnx_asr", "onnxruntime"])
def test_the_availability_check_needs_both_packages(monkeypatch, missing):
    monkeypatch.setattr(onnx_stt, "_onnx_asr", None)
    monkeypatch.setattr(onnx_stt.importlib.util, "find_spec", lambda name: None if name == missing else object())

    assert onnx_stt.is_onnx_available() is False


def test_cloud_pipeline_import_does_not_load_onnxruntime(monkeypatch):
    # Async Soniox can legitimately prewarm Silero when segmentation is enabled.
    monkeypatch.setenv("SCRIBER_SONIOX_MODE", "realtime")
    monkeypatch.setenv("SCRIBER_SEGMENT_SPEECH_WITH_VAD", "true")
    code = (
        "import sys; "
        "from src.pipeline import ScriberPipeline, _AnalyzerCache, _live_analyzer_diagnostics, "
        "_live_analyzer_requirements, HAS_SILERO_VAD, HAS_SMART_TURN; "
        "needs_vad, uses_st = _live_analyzer_requirements('soniox'); "
        "_AnalyzerCache.prewarm(include_vad=needs_vad, include_smart_turn=uses_st); "
        "diag = _live_analyzer_diagnostics(vad_processor=None, segmented_gate=None, "
        "segmented_provider=False, native_realtime_provider=True, stop_strategy='provider_manual', "
        "smart_turn_processor=None); "
        "loaded = any(n in sys.modules for n in ("
        "'onnxruntime', 'pipecat.audio.vad.silero', 'pipecat.audio.turn.smart_turn.local_smart_turn_v3')); "
        "print(HAS_SILERO_VAD, HAS_SMART_TURN, diag['sileroVadAvailable'], loaded)"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    parts = result.stdout.strip().splitlines()[-1].split()
    assert parts[-1] == "False"
    assert parts[0] == parts[2]


def test_lazy_silero_loader_wakes_onnxruntime_first(monkeypatch):
    import src.pipeline as pipeline_mod

    events: list[str] = []
    monkeypatch.setattr(
        onnx_import,
        "load_onnxruntime",
        lambda: events.append("load_onnxruntime"),
    )
    # Remove any cached attribute on src.pipeline so _load_silero_vad_analyzer runs.
    had_attr = "SileroVADAnalyzer" in vars(pipeline_mod)
    saved_attr = vars(pipeline_mod).pop("SileroVADAnalyzer", None)
    try:
        cls = pipeline_mod._load_silero_vad_analyzer()
        assert events == ["load_onnxruntime"]
        assert cls is not None
    finally:
        if had_attr:
            pipeline_mod.SileroVADAnalyzer = saved_attr
        else:
            vars(pipeline_mod).pop("SileroVADAnalyzer", None)
