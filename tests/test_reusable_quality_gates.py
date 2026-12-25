from __future__ import annotations

import json
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
QUALITY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "quality-gates.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-windows.yml"
HYBRID_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "hybrid-pr-checks.yml"


def test_release_and_pr_use_the_same_reusable_quality_workflow() -> None:
    quality = yaml.safe_load(QUALITY_WORKFLOW.read_text(encoding="utf-8"))
    release = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    hybrid = yaml.safe_load(HYBRID_WORKFLOW.read_text(encoding="utf-8"))

    assert release["jobs"]["quality-gates"]["uses"] == ("./.github/workflows/quality-gates.yml")
    assert hybrid["jobs"]["quality-gates"]["uses"] == ("./.github/workflows/quality-gates.yml")
    assert set(quality["jobs"]) == {
        "python-ruff",
        "python-full-suite",
        "frontend",
        "rust-desktop",
        "rust-audio",
    }


def test_quality_workflow_runs_every_requested_exact_revision_gate() -> None:
    raw = QUALITY_WORKFLOW.read_text(encoding="utf-8")

    assert raw.count("ref: ${{ github.sha }}") == 4
    assert "python -m ruff check src tests scripts" in raw
    assert "python -m ruff format --check src tests scripts" in raw
    assert "uses: ./.github/workflows/python-full-suite.yml" in raw
    for command in ("npm run check", "npm run lint", "npm test", "npm run build"):
        assert command in raw
    assert "cargo fmt --all -- --check" in raw
    assert "cargo clippy --locked --all-targets -- -D warnings" in raw
    assert "cargo test --locked --all-targets" in raw


def test_rust_quality_cache_cannot_publish_from_a_pr_or_replace_tests() -> None:
    workflow = yaml.safe_load(QUALITY_WORKFLOW.read_text(encoding="utf-8"))
    desktop = workflow["jobs"]["rust-desktop"]
    desktop_steps = {step["name"]: step for step in desktop["steps"]}
    desktop_restore = desktop_steps["Restore Rust desktop quality compilation cache"]
    desktop_save = desktop_steps["Save trusted Rust desktop quality compilation cache"]

    assert "needs" not in desktop  # Do not serialize Rust behind the frontend gate.
    assert desktop_restore["uses"] == "actions/cache/restore@v6"
    assert "if" not in desktop_restore
    assert desktop_save["uses"] == "actions/cache/save@v6"
    assert " ".join(desktop_save["if"].split()) == (
        "success() && github.repository == 'MyButtermilk/Scriber' && "
        "github.event_name == 'push' && github.ref == 'refs/heads/main' && "
        "steps.rust-quality-cache.outputs.cache-hit != 'true'"
    )
    assert desktop_save["with"]["key"] == "${{ steps.rust-quality-cache.outputs.cache-primary-key }}"
    desktop_names = list(desktop_steps)
    for name in ("Check Rust formatting", "Run Rust clippy", "Run Rust tests"):
        assert not {"if", "continue-on-error"} & desktop_steps[name].keys()
        assert (
            desktop_names.index(desktop_restore["name"])
            < desktop_names.index(name)
            < desktop_names.index(desktop_save["name"])
        )

    audio = workflow["jobs"]["rust-audio"]
    audio_steps = {step["name"]: step for step in audio["steps"]}
    audio_restore = audio_steps["Restore Rust audio quality compilation cache"]
    audio_save = audio_steps["Save trusted Rust audio quality compilation cache"]

    assert "needs" not in audio
    assert audio_restore["uses"] == "actions/cache/restore@v6"
    assert "if" not in audio_restore
    assert audio_save["uses"] == "actions/cache/save@v6"
    assert " ".join(audio_save["if"].split()) == (
        "success() && github.repository == 'MyButtermilk/Scriber' && "
        "github.event_name == 'push' && github.ref == 'refs/heads/main' && "
        "steps.rust-audio-quality-cache.outputs.cache-hit != 'true'"
    )
    assert audio_save["with"]["key"] == "${{ steps.rust-audio-quality-cache.outputs.cache-primary-key }}"
    audio_names = list(audio_steps)
    for name in (
        "Check standalone audio formatting",
        "Build and stage the standalone audio worker",
        "Run standalone audio clippy",
        "Run standalone audio tests",
        "Verify LocalVQE against pinned upstream reference",
    ):
        assert not {"if", "continue-on-error"} & audio_steps[name].keys()
        assert (
            audio_names.index(audio_restore["name"]) < audio_names.index(name) < audio_names.index(audio_save["name"])
        )
    # Old timestamps may only hide the LocalVQE sources that the exact key hashes.
    keep = audio_steps["Keep the unchanged LocalVQE build"]
    assert keep["if"] == "steps.rust-audio-quality-cache.outputs.cache-hit == 'true'"
    assert "-LiteralPath native\\scriber-localvqe -Recurse" in keep["run"]
    assert "'native/scriber-localvqe/**'" in audio_restore["with"]["key"]
    assert audio_names.index(audio_restore["name"]) < audio_names.index(keep["name"])
    assert (
        "scripts/stage_audio_worker.mjs --profile debug"
        in audio_steps["Build and stage the standalone audio worker"]["run"]
    )


def test_rust_quality_cache_binds_build_environment_and_excludes_release_or_credentials() -> None:
    workflow = yaml.safe_load(QUALITY_WORKFLOW.read_text(encoding="utf-8"))
    desktop = workflow["jobs"]["rust-desktop"]
    desktop_steps = {step["name"]: step for step in desktop["steps"]}
    desktop_env = desktop_steps["Identify Rust quality compilation environment"]["run"]
    desktop_restore = desktop_steps["Restore Rust desktop quality compilation cache"]["with"]
    desktop_save = desktop_steps["Save trusted Rust desktop quality compilation cache"]["with"]

    assert desktop["env"]["CARGO_INCREMENTAL"] == "1"
    for identity in (
        "rustc --version --verbose",
        "$env:RUNNER_OS",
        "$env:RUNNER_ARCH",
        "$env:ImageOS",
        "$env:ImageVersion",
        "$env:CARGO_INCREMENTAL",
        "$env:CARGO_PROFILE_DEV_DEBUG",
        "$env:RUSTFLAGS",
        "$env:CARGO_ENCODED_RUSTFLAGS",
        "$env:RUSTDOCFLAGS",
    ):
        assert identity in desktop_env
    assert "IsNullOrWhiteSpace" in desktop_env
    assert "throw" in desktop_env
    desktop_key = desktop_restore["key"]
    assert "scriber-rust-desktop-quality-v1-" in desktop_key
    assert "steps.rust-quality-environment.outputs.identity" in desktop_key
    for path in (
        "Frontend/src-tauri/Cargo.toml",
        "Frontend/src-tauri/crates/scriber-shell-core/Cargo.toml",
        "Frontend/src-tauri/crates/scriber-shell-core/build.rs",
        "Frontend/src-tauri/crates/scriber-shell-core/windows-test-manifest.xml",
        "Frontend/src-tauri/Cargo.lock",
        "Frontend/src-tauri/build.rs",
        "Frontend/src-tauri/tauri.conf.json",
        "Frontend/src-tauri/capabilities/**",
        ".cargo/config",
        ".cargo/config.toml",
        "Frontend/src-tauri/.cargo/config",
        "Frontend/src-tauri/.cargo/config.toml",
        ".github/workflows/quality-gates.yml",
    ):
        assert f"'{path}'" in desktop_key
    assert "github.sha" not in desktop_key
    assert "restore-keys" not in desktop_restore
    assert desktop_restore["path"] == desktop_save["path"]

    audio = workflow["jobs"]["rust-audio"]
    audio_steps = {step["name"]: step for step in audio["steps"]}
    audio_env = audio_steps["Identify Rust audio quality compilation environment"]["run"]
    audio_restore = audio_steps["Restore Rust audio quality compilation cache"]["with"]
    audio_save = audio_steps["Save trusted Rust audio quality compilation cache"]["with"]
    assert audio["env"]["CARGO_INCREMENTAL"] == "1"
    for identity in (
        "rustc --version --verbose",
        "$env:RUNNER_OS",
        "$env:RUNNER_ARCH",
        "$env:ImageOS",
        "$env:ImageVersion",
        "$env:CARGO_INCREMENTAL",
        "$env:CARGO_PROFILE_DEV_DEBUG",
        "$env:RUSTFLAGS",
        "$env:CARGO_ENCODED_RUSTFLAGS",
        "$env:RUSTDOCFLAGS",
    ):
        assert identity in audio_env
    audio_key = audio_restore["key"]
    assert "scriber-rust-audio-quality-v1-" in audio_key
    assert "steps.rust-audio-quality-environment.outputs.identity" in audio_key
    for path in (
        ".cargo/config",
        ".cargo/config.toml",
        "native/scriber-localvqe/**",
        "native/scriber-audio-sidecar/Cargo.toml",
        "native/scriber-audio-sidecar/Cargo.lock",
        "native/scriber-audio-sidecar/build.rs",
        "native/scriber-audio-sidecar/windows-app-manifest.xml",
        "scripts/stage_audio_worker.mjs",
        ".github/workflows/quality-gates.yml",
    ):
        assert f"'{path}'" in audio_key
    assert "github.sha" not in audio_key
    assert "restore-keys" not in audio_restore
    assert audio_restore["path"] == audio_save["path"]
    for restore in (desktop_restore, audio_restore):
        assert set(restore["path"].splitlines()) == {
            "~/.cargo/registry/index",
            "~/.cargo/registry/cache",
            "~/.cargo/registry/src",
            "~/.cargo/git/db",
            "Frontend/src-tauri/target/debug/.fingerprint",
            "Frontend/src-tauri/target/debug/build",
            "Frontend/src-tauri/target/debug/deps",
            "Frontend/src-tauri/target/debug/incremental",
        }


def test_quality_gates_reuse_validated_frontend_node_modules_cache_and_save_only_on_main() -> None:
    workflow = yaml.safe_load(QUALITY_WORKFLOW.read_text(encoding="utf-8"))
    frontend_steps = {step["name"]: step for step in workflow["jobs"]["frontend"]["steps"]}
    rust_steps = {step["name"]: step for step in workflow["jobs"]["rust-desktop"]["steps"]}
    audio_steps = {step["name"]: step for step in workflow["jobs"]["rust-audio"]["steps"]}
    assert frontend_steps["Set up cached frontend dependencies"]["uses"] == "./.github/actions/setup-frontend-deps"
    assert frontend_steps["Set up cached frontend dependencies"]["with"] == {"publish-cache": "true"}
    # Debug Tauri builds load devUrl and never read frontendDist.
    tauri = json.loads((REPO_ROOT / "Frontend" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
    assert tauri["build"]["devUrl"]
    manifest = (REPO_ROOT / "Frontend" / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
    assert "custom-protocol" not in manifest
    assert "Set up cached frontend dependencies" not in rust_steps
    assert "Set up cached frontend dependencies" not in audio_steps

    action = yaml.safe_load(
        (REPO_ROOT / ".github" / "actions" / "setup-frontend-deps" / "action.yml").read_text(encoding="utf-8")
    )
    steps = {step["name"]: step for step in action["runs"]["steps"]}
    assert steps["Set up Node"]["uses"] == "actions/setup-node@v6"
    assert steps["Set up Node"]["with"]["node-version-file"] == ".node-version"
    assert "cache" not in steps["Set up Node"]["with"]
    assert "Normalize-FirstJsonVersionProperties" in steps["Compute frontend dependency cache key"]["run"]
    assert "scriber-frontend-quality-node-modules-v1-" in steps["Compute frontend dependency cache key"]["run"]
    assert steps["Restore frontend node_modules cache"]["uses"] == "actions/cache/restore@v6"
    assert "restore-keys" not in steps["Restore frontend node_modules cache"]["with"]
    assert ".package-lock.json" in steps["Validate restored frontend dependencies"]["run"]
    assert steps["Install frontend dependencies"]["run"] == "npm ci --no-audit --no-fund"
    save = steps["Save trusted frontend node_modules cache"]
    assert save["uses"] == "actions/cache/save@v6"
    assert " ".join(save["if"].split()) == (
        "inputs.publish-cache == 'true' && "
        "github.repository == 'MyButtermilk/Scriber' && "
        "github.event_name == 'push' && "
        "github.ref == 'refs/heads/main' && "
        "steps.node-modules-validation.outputs.usable != 'true'"
    )
    gc = (REPO_ROOT / "scripts" / "ci" / "prune_obsolete_release_caches.ps1").read_text(encoding="utf-8")
    assert "Pattern = '^scriber-frontend-quality-node-modules-v1-'" in gc
