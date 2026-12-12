from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path


def test_browser_startup_can_write_more_than_a_pipe_buffer(monkeypatch, tmp_path):
    from scripts import measure_history_scroll_baseline as browser_tools

    popen = subprocess.Popen

    def noisy_browser(_args, **kwargs):
        return popen([sys.executable, "-c", "import sys; sys.stdout.write('x' * 262144); sys.stdout.flush()"], **kwargs)

    monkeypatch.setattr(browser_tools.subprocess, "Popen", noisy_browser)
    process = browser_tools.start_browser("inert", 12345, tmp_path, headed=False)
    try:
        assert process.wait(timeout=10) == 0
        assert (tmp_path / "browser-process.log").stat().st_size == 262144
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_history_scroll_does_not_count_prefetched_tabs(monkeypatch):
    from scripts import measure_history_scroll_baseline as browser_tools

    backend = browser_tools.MockBackend(port=0, item_count=200)

    class Page:
        async def call(self, method, params, timeout):
            assert method == "Page.navigate"
            assert params["url"].endswith("/file?view=list")
            for kind, offset in [("mic", 0), ("file", 0), ("youtube", 0), ("file", 100)]:
                backend.request_log.append({"type": kind, "offset": offset, "returned": 100})

    async def ready(*args, **kwargs):
        return {"virtualized": True, "maxVisibleCards": 24}

    monkeypatch.setattr(browser_tools, "wait_for_history_ready", ready)
    monkeypatch.setattr(browser_tools, "measure_scroll", ready)
    result = asyncio.run(
        browser_tools.run_scenario(
            Page(),
            backend,
            frontend_base_url="http://127.0.0.1",
            route="/file",
            view="list",
            args=browser_tools.parse_args(["--items", "200"]),
        )
    )
    assert result["ok"]
    assert result["apiOffsets"] == [0, 100]
    assert result["apiRequestCount"] == 2
    assert result["returnedItems"] == 200


def test_history_scroll_baseline_script_validate_only_writes_artifact(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[2]
    output_path = tmp_path / "history-scroll-baseline.json"

    result = subprocess.run(
        [
            sys.executable,
            "scripts/measure_history_scroll_baseline.py",
            "--validate-only",
            "--items",
            "20",
            "--routes",
            "/",
            "--views",
            "list",
            "--output",
            str(output_path),
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert output_path.exists()

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["summary"]["scenarioCount"] == 1
    assert payload["summary"]["itemCount"] == 20
    assert payload["summary"]["virtualized"] is True
    assert payload["scenarios"][0]["validateOnly"] is True
