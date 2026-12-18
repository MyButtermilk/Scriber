"""Select the warm single-runner or cold two-runner Windows release path.

This is a read-only GitHub probe. The cold two-runner split is selected only
for a ``v*`` tag when:
- Authenticode does not require a single runner,
- neither exact finished product (composed backend sidecar or Tauri binary) is
  already cached, AND
- at least one heavy reusable backend component (frozen Python runtime, Rust
  audio worker, Rust diarization worker, or FFmpeg Profile B) is absent from
  both Actions caches and durable internal release-cache artifacts.

When all four heavy backend components are already cached, backend preparation
is only a ~20s app-layer recomposition that overlaps Tauri compilation on a
single Windows runner via ``-ParallelizeIndependentBuilds`` without paying
cross-runner artifact upload/download/re-verification overhead.

Any probe failure falls back safely to the established single-runner path.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib.request import getproxies, proxy_bypass

try:
    from scripts.ci.github_release_api import GitHubApi, GitHubApiError
except ModuleNotFoundError:
    from github_release_api import GitHubApi, GitHubApiError  # type: ignore[import-not-found,no-redef]


class ProbeError(Exception):
    """Sanitized probe failure that triggers safe single-runner fallback."""


def _uses_https_proxy(host: str = "api.github.com") -> bool:
    proxies = getproxies()
    if not (proxies.get("https") or proxies.get("all")):
        return False
    return not proxy_bypass(host)


def _make_api_reader() -> Callable[[str, bool], dict[str, Any] | None]:
    token = (os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip()
    if token and not _uses_https_proxy():
        client = GitHubApi(token=token, timeout_sec=20.0)

        def read_http(endpoint: str, allow_not_found: bool) -> dict[str, Any] | None:
            normalized = endpoint if endpoint.startswith("/") else f"/{endpoint}"
            try:
                value = client.get_json(normalized, timeout_sec=20.0)
            except GitHubApiError as error:
                if allow_not_found and error.status_code == 404:
                    return None
                raise ProbeError("github_api_probe_failed") from None
            except Exception:
                raise ProbeError("github_api_probe_failed") from None
            if not isinstance(value, dict):
                raise ProbeError("invalid_github_api_json")
            return value

        return read_http

    def read_gh(endpoint: str, allow_not_found: bool) -> dict[str, Any] | None:
        try:
            completed = subprocess.run(
                [
                    "gh",
                    "api",
                    "--method",
                    "GET",
                    "-H",
                    "Accept: application/vnd.github+json",
                    "-H",
                    "X-GitHub-Api-Version: 2022-11-28",
                    endpoint,
                ],
                capture_output=True,
                text=True,
                timeout=20.0,
                check=False,
            )
        except OSError, subprocess.SubprocessError:
            raise ProbeError("gh_api_probe_failed") from None
        if completed.returncode != 0:
            if allow_not_found and "404" in (completed.stderr or ""):
                return None
            raise ProbeError("gh_api_probe_failed")
        try:
            value = json.loads(completed.stdout)
        except ValueError, TypeError:
            raise ProbeError("invalid_github_api_json") from None
        if not isinstance(value, dict):
            raise ProbeError("invalid_github_api_json")
        return value

    return read_gh


def _has_main_cache_key(reader: Callable[[str, bool], dict[str, Any] | None], repo: str, key: str) -> bool:
    escaped = quote(key, safe="")
    response = reader(f"/repos/{repo}/actions/caches?ref=refs%2Fheads%2Fmain&key={escaped}&per_page=100", False)
    if not isinstance(response, dict):
        raise ProbeError("invalid_cache_probe_response")
    caches = response.get("actions_caches")
    if not isinstance(caches, list):
        raise ProbeError("invalid_cache_probe_response")
    return any(isinstance(item, dict) and str(item.get("key", "")) == key for item in caches)


def _has_release_asset(
    reader: Callable[[str, bool], dict[str, Any] | None], repo: str, tag: str, asset_name: str
) -> bool:
    if not tag or not asset_name:
        return False
    response = reader(f"/repos/{repo}/releases/tags/{quote(tag, safe='')}", True)
    if response is None:
        return False
    assets = response.get("assets")
    if not isinstance(assets, list):
        return False
    return any(isinstance(item, dict) and str(item.get("name", "")) == asset_name for item in assets)


def plan_release_path(
    *,
    repo: str,
    git_ref: str,
    python_version: str,
    backend_sidecar_hash: str,
    tauri_app_binary_hash: str,
    backend_artifact_tag: str = "release-cache-backend-sidecar-v2",
    backend_runtime_hash: str = "",
    backend_runtime_artifact_tag: str = "release-cache-backend-runtime-v1",
    rust_audio_hash: str = "",
    rust_audio_artifact_tag: str = "release-cache-rust-audio-sidecar-v1",
    rust_diarization_hash: str = "",
    rust_diarization_artifact_tag: str = "release-cache-rust-diarization-sidecar-v1",
    ffmpeg_lock_hash: str = "",
    ffmpeg_artifact_tag: str = "ffmpeg-profile-b-n7.0-v4",
    ffmpeg_artifact_name: str = "scriber-ffmpeg-profile-b-n7.0-v4-Windows.zip",
    runner_os: str = "Windows",
    require_authenticode_signature: str = "",
    reader: Callable[[str, bool], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    is_tag_release = git_ref.startswith("refs/tags/v")
    authenticode_requires_single_runner = require_authenticode_signature == "1"

    backend_actions_key = f"scriber-backend-sidecar-v2-{runner_os}-python-{python_version}-{backend_sidecar_hash}"
    tauri_actions_key = f"scriber-tauri-app-binary-v2-{runner_os}-{tauri_app_binary_hash}"
    backend_asset_name = f"scriber-backend-sidecar-{runner_os}-python-{python_version}-{backend_sidecar_hash}.zip"

    probe_heavy_components = bool(
        backend_runtime_hash and rust_audio_hash and rust_diarization_hash and ffmpeg_lock_hash
    )

    backend_actions_ready = False
    tauri_actions_ready = False
    backend_release_ready = False
    runtime_actions_ready = False
    runtime_release_ready = False
    audio_actions_ready = False
    audio_release_ready = False
    diarization_actions_ready = False
    diarization_release_ready = False
    ffmpeg_actions_ready = False
    ffmpeg_release_ready = False
    probe_ok = True
    probe_error = ""

    api_reader = reader or _make_api_reader()
    if is_tag_release and not authenticode_requires_single_runner:
        tasks: dict[str, Callable[[], bool]] = {
            "backend_actions": lambda: _has_main_cache_key(api_reader, repo, backend_actions_key),
            "tauri_actions": lambda: _has_main_cache_key(api_reader, repo, tauri_actions_key),
            "backend_release": lambda: _has_release_asset(api_reader, repo, backend_artifact_tag, backend_asset_name),
        }
        if probe_heavy_components:
            runtime_key = f"scriber-backend-runtime-v1-{runner_os}-python-{python_version}-{backend_runtime_hash}"
            runtime_asset = f"scriber-backend-runtime-{runner_os}-python-{python_version}-{backend_runtime_hash}.zip"
            audio_key = f"scriber-rust-audio-sidecar-{runner_os}-{rust_audio_hash}"
            audio_asset = f"scriber-rust-audio-sidecar-{runner_os}-{rust_audio_hash}.zip"
            diarization_key = f"scriber-rust-diarization-sidecar-{runner_os}-{rust_diarization_hash}"
            diarization_asset = f"scriber-rust-diarization-sidecar-{runner_os}-{rust_diarization_hash}.zip"
            ffmpeg_key = f"scriber-ffmpeg-profile-b-msys2-{runner_os}-{ffmpeg_lock_hash}"
            tasks.update(
                {
                    "runtime_actions": lambda: _has_main_cache_key(api_reader, repo, runtime_key),
                    "runtime_release": lambda: _has_release_asset(
                        api_reader, repo, backend_runtime_artifact_tag, runtime_asset
                    ),
                    "audio_actions": lambda: _has_main_cache_key(api_reader, repo, audio_key),
                    "audio_release": lambda: _has_release_asset(api_reader, repo, rust_audio_artifact_tag, audio_asset),
                    "diarization_actions": lambda: _has_main_cache_key(api_reader, repo, diarization_key),
                    "diarization_release": lambda: _has_release_asset(
                        api_reader, repo, rust_diarization_artifact_tag, diarization_asset
                    ),
                    "ffmpeg_actions": lambda: _has_main_cache_key(api_reader, repo, ffmpeg_key),
                    "ffmpeg_release": lambda: _has_release_asset(
                        api_reader, repo, ffmpeg_artifact_tag, ffmpeg_artifact_name
                    ),
                }
            )

        try:
            with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as executor:
                futures = {name: executor.submit(fn) for name, fn in tasks.items()}
                results = {name: future.result() for name, future in futures.items()}
            backend_actions_ready = results["backend_actions"]
            tauri_actions_ready = results["tauri_actions"]
            backend_release_ready = results["backend_release"]
            if probe_heavy_components:
                runtime_actions_ready = results["runtime_actions"]
                runtime_release_ready = results["runtime_release"]
                audio_actions_ready = results["audio_actions"]
                audio_release_ready = results["audio_release"]
                diarization_actions_ready = results["diarization_actions"]
                diarization_release_ready = results["diarization_release"]
                ffmpeg_actions_ready = results["ffmpeg_actions"]
                ffmpeg_release_ready = results["ffmpeg_release"]
        except Exception as exc:
            probe_ok = False
            probe_error = str(exc) or "probe unavailable"

    backend_ready = backend_actions_ready or backend_release_ready
    runtime_ready = runtime_actions_ready or runtime_release_ready
    audio_ready = audio_actions_ready or audio_release_ready
    diarization_ready = diarization_actions_ready or diarization_release_ready
    ffmpeg_ready = ffmpeg_actions_ready or ffmpeg_release_ready
    heavy_components_ready = (
        probe_heavy_components and runtime_ready and audio_ready and diarization_ready and ffmpeg_ready
    )

    use_cold_path = (
        probe_ok
        and is_tag_release
        and not authenticode_requires_single_runner
        and not backend_ready
        and not tauri_actions_ready
        and not heavy_components_ready
    )

    if not is_tag_release:
        reason = "non-tag"
    elif not probe_ok:
        reason = "probe-failed"
    elif authenticode_requires_single_runner:
        reason = "authenticode-requires-single-runner"
    elif use_cold_path:
        reason = (
            "heavy-backend-component-and-tauri-missing"
            if probe_heavy_components
            else "backend-and-tauri-products-missing"
        )
    elif backend_ready and tauri_actions_ready:
        reason = "both-products-ready"
    elif backend_ready:
        reason = "backend-product-ready"
    elif tauri_actions_ready:
        reason = "tauri-product-ready"
    else:
        reason = "backend-components-ready-single-runner"

    return {
        "ok": probe_ok,
        "useColdPath": use_cold_path,
        "reason": reason,
        "authenticodeRequiresSingleRunner": authenticode_requires_single_runner,
        "backend": {
            "actionsCache": backend_actions_ready,
            "releaseArtifact": backend_release_ready,
            "ready": backend_ready,
        },
        "tauri": {
            "actionsCache": tauri_actions_ready,
            "ready": tauri_actions_ready,
        },
        "heavyBackendComponents": {
            "probed": probe_heavy_components,
            "allReady": heavy_components_ready,
            "backendRuntime": {
                "actionsCache": runtime_actions_ready,
                "releaseArtifact": runtime_release_ready,
                "ready": runtime_ready,
            },
            "rustAudio": {
                "actionsCache": audio_actions_ready,
                "releaseArtifact": audio_release_ready,
                "ready": audio_ready,
            },
            "rustDiarization": {
                "actionsCache": diarization_actions_ready,
                "releaseArtifact": diarization_release_ready,
                "ready": diarization_ready,
            },
            "ffmpeg": {
                "actionsCache": ffmpeg_actions_ready,
                "releaseArtifact": ffmpeg_release_ready,
                "ready": ffmpeg_ready,
            },
        },
        "error": "probe unavailable" if probe_error else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--git-ref", required=True)
    parser.add_argument("--python-version", required=True)
    parser.add_argument("--backend-sidecar-hash", required=True)
    parser.add_argument("--tauri-app-binary-hash", required=True)
    parser.add_argument("--backend-artifact-tag", default="release-cache-backend-sidecar-v2")
    parser.add_argument("--backend-runtime-hash", default="")
    parser.add_argument("--backend-runtime-artifact-tag", default="release-cache-backend-runtime-v1")
    parser.add_argument("--rust-audio-hash", default="")
    parser.add_argument("--rust-audio-artifact-tag", default="release-cache-rust-audio-sidecar-v1")
    parser.add_argument("--rust-diarization-hash", default="")
    parser.add_argument("--rust-diarization-artifact-tag", default="release-cache-rust-diarization-sidecar-v1")
    parser.add_argument("--ffmpeg-lock-hash", default="")
    parser.add_argument("--ffmpeg-artifact-tag", default="ffmpeg-profile-b-n7.0-v4")
    parser.add_argument("--ffmpeg-artifact-name", default="scriber-ffmpeg-profile-b-n7.0-v4-Windows.zip")
    parser.add_argument("--runner-os", default="Windows")
    parser.add_argument("--require-authenticode-signature", default="")
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args()

    payload = plan_release_path(
        repo=args.repo,
        git_ref=args.git_ref,
        python_version=args.python_version,
        backend_sidecar_hash=args.backend_sidecar_hash,
        tauri_app_binary_hash=args.tauri_app_binary_hash,
        backend_artifact_tag=args.backend_artifact_tag,
        backend_runtime_hash=args.backend_runtime_hash,
        backend_runtime_artifact_tag=args.backend_runtime_artifact_tag,
        rust_audio_hash=args.rust_audio_hash,
        rust_audio_artifact_tag=args.rust_audio_artifact_tag,
        rust_diarization_hash=args.rust_diarization_hash,
        rust_diarization_artifact_tag=args.rust_diarization_artifact_tag,
        ffmpeg_lock_hash=args.ffmpeg_lock_hash,
        ffmpeg_artifact_tag=args.ffmpeg_artifact_tag,
        ffmpeg_artifact_name=args.ffmpeg_artifact_name,
        runner_os=args.runner_os,
        require_authenticode_signature=args.require_authenticode_signature,
    )
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(f"use-cold-path={str(payload['useColdPath']).lower()}\n")
            output.write(f"reason={payload['reason']}\n")
            output.write(f"backend-ready={str(payload['backend']['ready']).lower()}\n")
            output.write(f"tauri-ready={str(payload['tauri']['ready']).lower()}\n")
            output.write(
                f"heavy-backend-components-ready={str(payload['heavyBackendComponents']['allReady']).lower()}\n"
            )
    if not payload["ok"]:
        sys.stderr.write("Release fast-path probe failed; retaining the safe single-runner path.\n")
    print(json.dumps(payload, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
