"""Verify the locked public QuickJS wrapper release-cache asset over Keep-Alive HTTPS."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from scripts.ci.github_release_api import GitHubApi

REPO_ROOT = Path(__file__).resolve().parents[2]
TAG = "release-cache-quickjs-wrapper-v3"
EXPECTED_NAME = "scriber-quickjs-wrapper-v3-windows-x86_64.exe"
LOCK_REL_PATH = Path("packaging") / "quickjs-youtube-runtime-lock-v1.json"


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
    return total, digest.hexdigest().lower()


def verify_quickjs_wrapper_cache_asset(
    *,
    repo: str,
    api: Any,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    resolved_lock = lock_path or (REPO_ROOT / LOCK_REL_PATH)
    lock = json.loads(resolved_lock.read_text(encoding="utf-8-sig"))
    if str(lock.get("contract") or "") != "ScriberQuickJsWrapperRuntimeLockV1":
        raise ValueError("QuickJS wrapper runtime lock contract is invalid.")

    artifact = lock.get("wrapper", {}).get("artifact", {})
    expected_url = f"https://github.com/{repo}/releases/download/{TAG}/{EXPECTED_NAME}"
    expected_length = int(artifact.get("length") or 0)
    expected_sha256 = str(artifact.get("sha256") or "").lower()
    if (
        str(artifact.get("fileName") or "") != EXPECTED_NAME
        or str(artifact.get("url") or "") != expected_url
        or expected_length <= 0
        or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
    ):
        raise ValueError(f"QuickJS wrapper cache artifact lock is invalid for repository '{repo}'.")

    release = api.get_json(f"/repos/{repo}/releases/tags/{TAG}")
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise ValueError(f"QuickJS wrapper cache release '{TAG}' is unavailable.")
    matching = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == EXPECTED_NAME]
    if len(matching) != 1:
        raise ValueError(f"QuickJS wrapper cache release must contain exactly one '{EXPECTED_NAME}' asset.")
    asset = matching[0]
    asset_id = asset.get("id")
    if (
        type(asset_id) is not int
        or asset_id < 1
        or int(asset.get("size") or -1) != expected_length
        or str(asset.get("digest") or "").lower() != f"sha256:{expected_sha256}"
    ):
        raise ValueError("QuickJS wrapper cache release metadata differs from its protected identity.")

    with tempfile.TemporaryDirectory(prefix="scriber-quickjs-cache-check-") as temp_dir:
        destination = Path(temp_dir) / EXPECTED_NAME
        downloaded = api.download_asset(
            f"/repos/{repo}/releases/assets/{asset_id}",
            destination=destination,
            max_bytes=expected_length,
        )
        if (
            downloaded.get("sizeBytes") != expected_length
            or str(downloaded.get("sha256") or "").lower() != expected_sha256
        ):
            raise ValueError("Downloaded QuickJS wrapper cache asset differs from its protected identity.")
        stored_length, stored_sha256 = _sha256_file(destination)
        if stored_length != expected_length or stored_sha256 != expected_sha256:
            raise ValueError("Downloaded QuickJS wrapper cache asset differs from its protected identity.")

    return {
        "contract": "ScriberQuickJsWrapperCacheAssetCheckV1",
        "ok": True,
        "tag": TAG,
        "asset": EXPECTED_NAME,
        "length": expected_length,
        "sha256": expected_sha256,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--lock-path", type=Path, default=None)
    args = parser.parse_args(argv)

    token = (os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        print("GH_TOKEN or GITHUB_TOKEN is required for Keep-Alive QuickJS asset verification.", file=sys.stderr)
        return 2

    api = GitHubApi(token=token, timeout_sec=30.0)
    try:
        result = verify_quickjs_wrapper_cache_asset(repo=args.repo, api=api, lock_path=args.lock_path)
    finally:
        api.close()
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
