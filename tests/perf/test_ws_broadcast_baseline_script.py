from __future__ import annotations

import json
from pathlib import Path

from scripts import measure_ws_broadcast_baseline


def test_ws_broadcast_baseline_script_writes_benchmark_artifact(tmp_path: Path, controller_database: Path):
    output_path = tmp_path / "ws-baseline.json"

    exit_code = measure_ws_broadcast_baseline.main(
        [
            "--iterations",
            "2",
            "--warmup",
            "1",
            "--clients",
            "1,2",
            "--output",
            str(output_path),
        ]
    )

    assert exit_code == 0
    assert output_path.exists()

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["summary"]["jsonSerialize"]["iterations"] == 2
    assert payload["summary"]["broadcastNoClients"]["clientCount"] == 0
    assert [item["clientCount"] for item in payload["summary"]["broadcastWithClients"]] == [1, 2]
    assert payload["summary"]["broadcastWithClients"][0]["sendCalls"] == 3
    assert payload["summary"]["broadcastWithClients"][1]["sendCalls"] == 6
