from __future__ import annotations

import json
from pathlib import Path

from scripts import measure_upload_export_baseline


def test_upload_export_baseline_script_writes_benchmark_artifact(tmp_path: Path, controller_database: Path):
    output_path = tmp_path / "upload-export-baseline.json"

    exit_code = measure_upload_export_baseline.main(
        [
            "--upload-files",
            "2",
            "--upload-size-mb",
            "0.05",
            "--upload-chunk-mb",
            "0.02",
            "--export-iterations",
            "1",
            "--export-concurrency",
            "1",
            "--export-paragraphs",
            "5",
            "--output",
            str(output_path),
        ]
    )

    assert exit_code == 0
    assert output_path.exists()

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["summary"]["upload"]["fileCount"] == 2
    assert payload["summary"]["upload"]["ok"] is True
    assert payload["summary"]["export"]["totalExports"] == 2
    assert payload["summary"]["export"]["byFormat"]["pdf"]["ok"] is True
    assert payload["summary"]["export"]["byFormat"]["docx"]["ok"] is True
    responsiveness = payload["summary"]["endpointResponsiveness"]
    assert responsiveness["ok"] is True
    assert responsiveness["sampleCount"] >= 2
    assert responsiveness["endpoints"]["health"]["durations"]["count"] >= 1
    assert responsiveness["endpoints"]["state"]["durations"]["count"] >= 1
