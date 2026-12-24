from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from aiohttp import ClientSession

from scripts import smoke_frontend_browser

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_layout_evidence_preserves_unicode_on_a_windows_console(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = {"labels": ["↑ ↓", "↵", "Tür schließen", "🎙️"]}
    path = tmp_path / "layout.json"
    smoke_frontend_browser.write_result(report, str(path))

    assert json.loads(capsys.readouterr().out.encode("ascii")) == report
    assert "↑ ↓" in path.read_text(encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8")) == report


@pytest.mark.parametrize("fast_tab_switch", [False, True])
def test_frontend_browser_smoke_validate_only_writes_requested_plan(tmp_path: Path, fast_tab_switch: bool) -> None:
    output_path = tmp_path / "nested" / "frontend-browser-smoke.json"
    command = [
        sys.executable,
        "scripts/smoke_frontend_browser.py",
        "--validate-only",
        "--routes",
        "/,/settings",
        "--output",
        str(output_path),
    ]
    if fast_tab_switch:
        command.append("--fast-tab-switch")

    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert json.loads(result.stdout) == payload
    assert payload["ok"] is True
    assert payload["summary"]["validateOnly"] is True
    assert payload["summary"]["routes"] == ["/", "/settings"]
    assert [item["route"] for item in payload["scenarios"]] == ["/", "/settings"]
    assert payload["summary"]["routeCount"] == len(payload["scenarios"])
    assert payload["summary"]["interactionCheckCount"] == len(payload["summary"]["interactionChecks"])
    assert ("fast-tab-switch" in payload["summary"]["interactionChecks"]) is fast_tab_switch
    if fast_tab_switch:
        assert payload["fastTabSwitchCheck"]["validateOnly"] is True
    else:
        assert payload["fastTabSwitchCheck"] is None


def test_layout_smoke_covers_every_workspace_and_only_navigates_known_routes():
    args = smoke_frontend_browser.parse_args(["--layout", "de-dark"])
    assert set(args.routes) == {
        "/",
        "/file",
        "/youtube",
        "/podcasts",
        "/settings",
        "/meetings",
        "/debug",
        "/transcript/file-00001",
    }
    assert args.widths == [1280, 960, 390]
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--layout", "en-light", "--routes", "//example.invalid"])


def test_empty_library_layout_omits_detail_and_interaction_scenarios() -> None:
    args = smoke_frontend_browser.parse_args(["--layout", "de-dark", "--items", "0"])
    assert args.items == 0
    assert set(args.routes) == {"/", "/file", "/youtube", "/meetings", "/podcasts", "/settings", "/debug"}
    for extra in (
        [],
        ["--layout", "en-light", "--routes", "/meetings/example-0"],
        ["--layout", "de-dark", "--connection-states"],
    ):
        with pytest.raises(SystemExit):
            smoke_frontend_browser.parse_args(["--items", "0", *extra])


@pytest.mark.asyncio
async def test_cohere_layout_simulates_q4_verification_without_changing_provider() -> None:
    smoke = smoke_frontend_browser
    route = "/settings#setting-onnx"
    assert smoke.parse_args(["--layout", "de-light", "--routes", route]).routes == [route]
    backend = smoke.FrontendSmokeBackend(port=smoke.find_free_port(), item_count=0)
    await backend.start()
    try:
        async with ClientSession(base_url=backend.base_url) as session:
            pair = {"modelId": "cohere-transcribe-2", "quantization": "q4"}
            async with session.post("/api/onnx/download", json=pair) as response:
                assert response.status == 404
            backend.reset_cohere_sample()
            async with session.get("/api/onnx/models") as response:
                catalog = await response.json()
            assert catalog["quantization"] == "int8"
            model = next(row for row in catalog["models"] if row["id"] == pair["modelId"])
            assert not model["downloaded"] and model["supportedQuantizations"] == ["q4"]
            assert len(model["languages"]) == 14 and not model["supportsTimestamps"]
            async with session.ws_connect("/ws") as socket:
                await socket.receive_json(timeout=3)  # Initial recorder state.
                pending = asyncio.create_task(session.post("/api/onnx/download", json=pair))
                try:
                    verifying = await socket.receive_json(timeout=3)
                    assert verifying["type"] == "onnx_download_progress" and verifying["progress"] == 99.9
                    assert verifying["status"] == "downloading" and not pending.done()
                finally:
                    assert backend.cohere_gate is not None
                    backend.cohere_gate.set()
                    async with await pending as response:
                        assert await response.json() == {"success": True, **pair}
                assert (await socket.receive_json(timeout=3))["status"] == "ready"
            async with session.get("/api/onnx/models") as response:
                updated = (await response.json())["models"]
            assert next(row for row in updated if row["id"] == pair["modelId"])["downloaded"]
            assert backend.settings["defaultSttService"] == "soniox" and not backend.settings_patches
            assert backend.cohere_downloads == 1
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_channel_layout_has_an_isolated_post_fixture_and_no_implicit_transcriptions() -> None:
    smoke = smoke_frontend_browser
    args = smoke.parse_args(
        [
            "--layout",
            "de-dark",
            "--routes",
            "/youtube#channels",
            "--widths",
            "320",
            "390",
            "1280",
            "--accessibility",
            "contrast",
        ]
    )
    assert args.routes == ["/youtube#channels"] and args.widths == [320, 390, 1280]
    backend = smoke.FrontendSmokeBackend(port=smoke.find_free_port(), item_count=1)
    await backend.start()
    try:
        async with ClientSession(base_url=backend.base_url) as session:
            route = "/api/youtube/channel"
            async with session.get("/api/youtube/search", params={"q": smoke.CHANNEL_SEARCH}) as response:
                hit = (await response.json())["items"][0]
            assert hit["channelId"] == smoke.CHANNEL_ID
            async with session.post(route, json={"source": hit["channelId"]}) as response:
                assert response.headers["Cache-Control"] == "no-store"
                assert (await response.json())["items"] == [hit]
            async with session.post(route, json={"source": smoke.SECOND_CHANNEL_HANDLE}) as response:
                second = await response.json()
            assert second["channelId"] == smoke.SECOND_CHANNEL_ID
            assert second["items"][0]["channelId"] == second["channelId"]
            assert second["items"][0]["videoId"] != hit["videoId"]
            backend.youtube_channel_publication = "2026-01-02T03:04:05.000Z"
            async with session.post(route, json={"source": smoke.CHANNEL_ID}) as response:
                fresh, existing = (await response.json())["items"]
            async with session.post(route + "/search", json={"query": smoke.CHANNEL_NAME}) as response:
                named = (await response.json())["items"]
            assert [row["channelId"] for row in named] == [smoke.CHANNEL_ID, smoke.SECOND_CHANNEL_ID]
            assert backend.youtube_name_searches == [smoke.CHANNEL_NAME]
            assert existing == hit and fresh["publishedAt"] == backend.youtube_channel_publication
            assert fresh["videoId"] != existing["videoId"]
            backend.youtube_channel_offline = True
            async with session.post(route, json={"source": smoke.CHANNEL_ID}) as response:
                assert response.status == 502 and (await response.json())["code"] == "youtube_offline"
            async with session.get(route) as response:
                assert response.status == 405
            async with session.post(route + "?source=unknown", json={"source": smoke.CHANNEL_ID}) as response:
                assert response.status == 400
            assert backend.youtube_channel_requests == [
                smoke.CHANNEL_ID,
                smoke.SECOND_CHANNEL_HANDLE,
                smoke.CHANNEL_ID,
                smoke.CHANNEL_ID,
                "invalid",
            ]
            assert not backend.youtube_transcribe_requests
    finally:
        await backend.close()


def test_channel_preview_requires_the_full_action_and_uncovered_error_before_test_scrolling() -> None:
    placement = {
        "height": 844,
        "targets": {
            "title": {"top": 785, "bottom": 827, "hit": True},
            "subscribe": {"top": 838, "bottom": 878, "hit": True},
            "help": {"top": -390, "bottom": -186, "hit": False},
            "covered": {"top": 10, "bottom": 70, "hit": False},
        },
    }
    assert smoke_frontend_browser.hidden_channel_targets(placement) == ["subscribe", "help", "covered"]


def test_accessibility_checks_are_scoped_to_workspace_samples() -> None:
    parse = smoke_frontend_browser.parse_args
    for mode in ("standard", "contrast"):
        args = parse(["--layout", "en-dark", "--accessibility", mode])
        assert args.accessibility == mode
    for extra in ([], ["--layout", "de-dark", "--connection-states"], ["--layout", "en-light", "--auxiliary-windows"]):
        with pytest.raises(SystemExit):
            parse(["--accessibility", "contrast", *extra])


def test_display_scale_only_applies_to_workspace_layouts() -> None:
    parse = smoke_frontend_browser.parse_args
    assert parse(["--layout", "de-light", "--display-scale", "1.25"]).display_scale == 1.25
    for extra in ([], ["--layout", "de-dark", "--auxiliary-windows"], ["--layout", "en-light", "--connection-states"]):
        with pytest.raises(SystemExit):
            parse([*extra, "--display-scale", "1.5"])


def test_layout_end_only_applies_to_workspace_layouts() -> None:
    args = smoke_frontend_browser.parse_args(["--layout", "de-light", "--routes", "/settings", "--layout-end"])
    assert args.layout_end and args.routes == ["/settings"]
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--layout-end"])
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--layout", "de-light", "--layout-end", "--auxiliary-windows"])


def test_connection_states_are_isolated_from_other_browser_scenarios() -> None:
    args = smoke_frontend_browser.parse_args(["--layout", "de-dark", "--connection-states"])
    assert args.connection_states
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--connection-states"])
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--layout", "de-light", "--connection-states", "--auxiliary-windows"])


def test_overlay_samples_use_the_isolated_recording_window() -> None:
    parse = smoke_frontend_browser.parse_args
    args = parse(["--layout", "en-light", "--overlay-samples"])
    assert args.auxiliary_windows and args.overlay_samples
    for extra in ([], ["--layout", "de-dark", "--routes", "/"], ["--layout", "en-light", "--connection-states"]):
        with pytest.raises(SystemExit):
            parse([*extra, "--overlay-samples"])


def test_auxiliary_windows_use_their_own_layout_scenarios() -> None:
    args = smoke_frontend_browser.parse_args(["--layout", "en-dark", "--auxiliary-windows"])
    assert args.auxiliary_windows is True
    assert args.layout == "en-dark"
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--auxiliary-windows"])
    with pytest.raises(SystemExit):
        smoke_frontend_browser.parse_args(["--layout", "de-dark", "--auxiliary-windows", "--routes", "/"])


class _SummaryReadingTrackCdp:
    def __init__(self, *, fail_phase: str = "", sticky_clear: bool = False) -> None:
        self.fail_phase = fail_phase
        self.sticky_clear = sticky_clear
        self.override_active = False
        self.viewport_width = 1280
        self.viewport_height = 900
        self.device_pixel_ratio = 1.0
        self.calls: list[str] = []
        self.mouse_events: list[dict[str, object]] = []
        self.phases: list[str] = []
        self.restore_attempted = False

    async def call(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        del timeout
        self.calls.append(method)
        if method == "Emulation.setDeviceMetricsOverride":
            self.override_active = True
            assert params is not None
            self.viewport_width = int(params["width"])
            self.viewport_height = int(params["height"])
            self.device_pixel_ratio = float(params["deviceScaleFactor"])
        elif method == "Emulation.clearDeviceMetricsOverride":
            self.override_active = False
            if not self.sticky_clear:
                self.viewport_width = 1280
                self.viewport_height = 900
                self.device_pixel_ratio = 1.0
        elif method == "Input.dispatchMouseEvent":
            assert params is not None
            self.mouse_events.append(params)
        return {}

    async def evaluate(self, expression: str, *, timeout: float | None = None) -> dict[str, object]:
        del timeout
        phase = ""
        if ".restore()" in expression:
            phase = "restore"
            self.restore_attempted = True
        elif ".summary-document" in expression:
            phase = "ready"
        elif "const scrollDelta =" in expression:
            phase = "wheel"
        elif "current.hash === current.targetHref" in expression:
            phase = "navigation"
        elif "current.transcriptExpanded && current.transcriptTextVisible" in expression:
            phase = "transcript"
        if phase:
            self.phases.append(phase)
            if self.fail_phase == phase:
                raise RuntimeError(f"synthetic summary {phase} failure")
            return {
                "ok": self.viewport_width == 2048,
                "viewportWidth": self.viewport_width,
                "viewportHeight": self.viewport_height,
                "wheelTarget": {"ok": True, "x": 900, "y": 500},
                "tocTarget": {"ok": True, "x": 400, "y": 600},
                "transcriptTarget": {"ok": True, "x": 900, "y": 1150},
                "transcriptExpanded": False,
            }
        return {
            "viewportWidth": self.viewport_width,
            "viewportHeight": self.viewport_height,
            "devicePixelRatio": self.device_pixel_ratio,
        }


@pytest.mark.asyncio
async def test_summary_reading_track_measures_at_wide_viewport_and_restores_it() -> None:
    cdp = _SummaryReadingTrackCdp()

    result = await smoke_frontend_browser.exercise_summary_reading_track(cdp, timeout_sec=1)

    assert result["ok"] is True
    assert result["state"]["viewportWidth"] == 2048
    assert result["viewportRestored"] is True
    assert result["pageRestored"] is True
    assert result["originalViewport"] == result["restoredViewport"]
    assert [method for method in cdp.calls if method.startswith("Emulation.")] == [
        "Emulation.setDeviceMetricsOverride",
        "Emulation.clearDeviceMetricsOverride",
    ]
    assert cdp.mouse_events[0] == {"type": "mouseWheel", "x": 900, "y": 500, "deltaX": 0, "deltaY": 640}
    assert [event["type"] for event in cdp.mouse_events[1:]] == [
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
    ]
    assert cdp.phases == ["ready", "wheel", "navigation", "transcript", "restore"]
    assert cdp.override_active is False


@pytest.mark.asyncio
async def test_summary_reading_track_reapplies_original_metrics_when_clear_is_sticky() -> None:
    cdp = _SummaryReadingTrackCdp(sticky_clear=True)

    result = await smoke_frontend_browser.exercise_summary_reading_track(cdp, timeout_sec=1)

    assert result["ok"] is True
    assert result["viewportRestored"] is True
    assert result["restoredViewport"] == {
        "viewportWidth": 1280,
        "viewportHeight": 900,
        "devicePixelRatio": 1.0,
    }
    assert [method for method in cdp.calls if method.startswith("Emulation.")] == [
        "Emulation.setDeviceMetricsOverride",
        "Emulation.clearDeviceMetricsOverride",
        "Emulation.setDeviceMetricsOverride",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_phase", ["ready", "navigation", "restore"])
async def test_summary_reading_track_restores_page_and_viewport_after_failure(fail_phase: str) -> None:
    cdp = _SummaryReadingTrackCdp(fail_phase=fail_phase)

    with pytest.raises(RuntimeError, match=f"synthetic summary {fail_phase} failure"):
        await smoke_frontend_browser.exercise_summary_reading_track(cdp, timeout_sec=1)

    assert [method for method in cdp.calls if method.startswith("Emulation.")] == [
        "Emulation.setDeviceMetricsOverride",
        "Emulation.clearDeviceMetricsOverride",
    ]
    assert cdp.restore_attempted is True
    assert cdp.override_active is False
