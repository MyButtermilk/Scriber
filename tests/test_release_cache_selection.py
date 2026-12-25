from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from pathlib import Path

from script_cases import ScriptCase, run_script_cases

REPO_ROOT = Path(__file__).resolve().parents[1]
SELECT_BACKEND_CACHE = REPO_ROOT / "scripts" / "ci" / "select_backend_sidecar_cache_entry.ps1"


def test_backend_sidecar_cache_selection_keeps_only_the_attested_entry(tmp_path: Path) -> None:
    fixture_root = REPO_ROOT / "build" / f"cache-selection-test-{uuid.uuid4().hex}"
    selected_key = "a" * 64
    manifest_keys = {"attested": selected_key, "prefix-collision": ("a" * 24) + ("c" * 40)}
    cases = []
    try:
        for name, manifest_key in manifest_keys.items():
            cache_root = fixture_root / name / "cache"
            metadata_path = fixture_root / name / "sidecar-build-metadata.json"
            selected = cache_root / selected_key[:24]
            stale = cache_root / ("b" * 24)
            (selected / "scriber-backend").mkdir(parents=True)
            (selected / "scriber-backend" / "scriber-backend.exe").write_bytes(b"selected")
            (selected / "cache-manifest.json").write_text(
                json.dumps(
                    {
                        "cacheKey": manifest_key,
                        "sidecarSha256": hashlib.sha256(b"selected").hexdigest(),
                        "sidecarLength": len(b"selected"),
                    }
                ),
                encoding="utf-8",
            )
            stale.mkdir()
            (stale / "stale.bin").write_bytes(b"stale")
            metadata_path.write_text(json.dumps({"cache": {"key": selected_key}}), encoding="utf-8")
            cases.append(
                ScriptCase(
                    SELECT_BACKEND_CACHE,
                    {
                        "CacheRoot": str(cache_root.relative_to(REPO_ROOT)),
                        "MetadataPath": str(metadata_path.relative_to(REPO_ROOT)),
                    },
                )
            )
        attested, collision = run_script_cases(tmp_path, cases, shell="pwsh")

        assert not attested.failed, attested.output
        assert [path.name for path in (fixture_root / "attested/cache").iterdir()] == [selected_key[:24]]
        # A colliding prefix must be rejected before anything is pruned.
        assert collision.failed
        assert "manifest key does not match" in collision.output
        remaining = {path.name for path in (fixture_root / "prefix-collision/cache").iterdir()}
        assert remaining == {selected_key[:24], "b" * 24}
    finally:
        shutil.rmtree(fixture_root, ignore_errors=True)
