from __future__ import annotations

import json
from pathlib import Path

from scripts import check_transcript_buffer_growth


def test_transcript_buffer_growth_script_guards_long_session_shape(tmp_path: Path) -> None:
    output_path = tmp_path / "transcript-buffer-growth.json"

    exit_code = check_transcript_buffer_growth.main(
        [
            "--segments",
            "120",
            "--segment-chars",
            "64",
            "--metadata-read-interval",
            "7",
            "--output",
            str(output_path),
        ]
    )

    assert exit_code == 0
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["segments"] == 120
    assert payload["preMaterializeContentChars"] == 64
    assert payload["pendingBeforeMaterialize"] == 119
    assert payload["materializedContentChars"] == payload["expectedContentChars"]
    assert payload["metadataContentLeaked"] is False
    assert payload["checks"]["appendDidNotMaterializePendingSegments"] is True
    assert payload["checks"]["pendingSegmentsClearedAfterMaterialize"] is True
