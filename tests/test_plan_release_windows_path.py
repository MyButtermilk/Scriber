from __future__ import annotations

from typing import Any

import pytest

from scripts.ci import plan_release_windows_path as planner

REPO = "MyButtermilk/Scriber"
PYTHON_VERSION = "3.15.3"
BACKEND_HASH = "a" * 64
TAURI_HASH = "b" * 64
RUNTIME_HASH = "c" * 64
AUDIO_HASH = "d" * 64
DIARIZATION_HASH = "e" * 64
FFMPEG_LOCK_HASH = "f" * 64


def _base_kwargs(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "repo": REPO,
        "git_ref": "refs/tags/v0.5.173",
        "python_version": PYTHON_VERSION,
        "backend_sidecar_hash": BACKEND_HASH,
        "tauri_app_binary_hash": TAURI_HASH,
        "backend_runtime_hash": RUNTIME_HASH,
        "rust_audio_hash": AUDIO_HASH,
        "rust_diarization_hash": DIARIZATION_HASH,
        "ffmpeg_lock_hash": FFMPEG_LOCK_HASH,
    }
    kwargs.update(overrides)
    return kwargs


class FakeReader:
    def __init__(self, *, cache_keys: set[str] | None = None, release_assets: dict[str, set[str]] | None = None):
        self.cache_keys = cache_keys or set()
        self.release_assets = release_assets or {}
        self.calls: list[str] = []

    def __call__(self, endpoint: str, allow_not_found: bool) -> dict[str, Any] | None:
        self.calls.append(endpoint)
        if "/actions/caches?" in endpoint:
            return {"actions_caches": [{"key": key} for key in self.cache_keys]}
        if "/releases/tags/" in endpoint:
            tag = endpoint.rsplit("/", 1)[1]
            if tag not in self.release_assets:
                if allow_not_found:
                    return None
                raise planner.ProbeError("not_found")
            return {"assets": [{"name": name} for name in self.release_assets[tag]]}
        raise AssertionError(f"Unexpected endpoint: {endpoint}")


def test_non_tag_and_authenticode_stay_single_runner_without_probing() -> None:
    reader = FakeReader()
    non_tag = planner.plan_release_path(**_base_kwargs(git_ref="refs/heads/main", reader=reader))
    assert non_tag["useColdPath"] is False
    assert non_tag["reason"] == "non-tag"
    assert not reader.calls

    auth = planner.plan_release_path(**_base_kwargs(require_authenticode_signature="1", reader=reader))
    assert auth["useColdPath"] is False
    assert auth["reason"] == "authenticode-requires-single-runner"
    assert not reader.calls


def test_warm_heavy_backend_components_select_single_runner_even_when_exact_products_miss() -> None:
    reader = FakeReader(
        cache_keys={
            f"scriber-backend-runtime-v1-Windows-python-{PYTHON_VERSION}-{RUNTIME_HASH}",
            f"scriber-rust-audio-sidecar-Windows-{AUDIO_HASH}",
            f"scriber-ffmpeg-profile-b-msys2-Windows-{FFMPEG_LOCK_HASH}",
        },
        release_assets={
            "release-cache-rust-diarization-sidecar-v1": {
                f"scriber-rust-diarization-sidecar-Windows-{DIARIZATION_HASH}.zip"
            }
        },
    )
    result = planner.plan_release_path(**_base_kwargs(reader=reader))
    assert result["ok"] is True
    assert result["useColdPath"] is False
    assert result["reason"] == "backend-components-ready-single-runner"
    assert result["heavyBackendComponents"]["allReady"] is True


@pytest.mark.parametrize("missing", ["runtime", "audio", "diarization", "ffmpeg"])
def test_any_missing_heavy_backend_component_selects_two_runner_cold_path(missing: str) -> None:
    all_keys = {
        "runtime": f"scriber-backend-runtime-v1-Windows-python-{PYTHON_VERSION}-{RUNTIME_HASH}",
        "audio": f"scriber-rust-audio-sidecar-Windows-{AUDIO_HASH}",
        "diarization": f"scriber-rust-diarization-sidecar-Windows-{DIARIZATION_HASH}",
        "ffmpeg": f"scriber-ffmpeg-profile-b-msys2-Windows-{FFMPEG_LOCK_HASH}",
    }
    cache_keys = {value for name, value in all_keys.items() if name != missing}
    result = planner.plan_release_path(**_base_kwargs(reader=FakeReader(cache_keys=cache_keys)))
    assert result["ok"] is True
    assert result["useColdPath"] is True
    assert result["reason"] == "heavy-backend-component-and-tauri-missing"
    assert result["heavyBackendComponents"]["allReady"] is False


def test_exact_product_hit_stays_single_runner_even_if_heavy_components_missing() -> None:
    reader = FakeReader(cache_keys={f"scriber-tauri-app-binary-v2-Windows-{TAURI_HASH}"})
    result = planner.plan_release_path(**_base_kwargs(reader=reader))
    assert result["ok"] is True
    assert result["useColdPath"] is False
    assert result["reason"] == "tauri-product-ready"


def test_probe_error_falls_back_safely_to_single_runner() -> None:
    def failing_reader(_endpoint: str, _allow_not_found: bool) -> dict[str, Any] | None:
        raise planner.ProbeError("github_api_probe_failed")

    result = planner.plan_release_path(**_base_kwargs(reader=failing_reader))
    assert result["ok"] is False
    assert result["useColdPath"] is False
    assert result["reason"] == "probe-failed"
    assert result["error"] == "probe unavailable"
