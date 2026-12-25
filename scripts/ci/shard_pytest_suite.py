"""Deterministically shard the pytest suite by whole test files.

Each shard lists the test files on disk, balances them across ``shard_count``
buckets by measured duration with deterministic path tie-breaking, verifies that
the partition is complete and pairwise disjoint, and runs pytest on its bucket
(preserving ``--dist loadfile`` isolation). ``--verify-only`` additionally proves
that the listing equals pytest's own collection. The suite runs that check once,
so the shards do not each pay for collecting the whole repository.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Measured Windows hosted-runner per-file test CPU durations (seconds, mean of the
# JUnit XMLs from Hybrid PR Checks runs 51597264925 and 51598125683, 2026-12-24)
# so LPT sharding balances runtime instead of file count.
KNOWN_FILE_DURATION_WEIGHTS: dict[str, float] = {
    "tests/test_web_api_jobs.py": 76.0,
    "tests/data/test_meeting_store.py": 46.9,
    "tests/test_podcasts.py": 45.6,
    "tests/test_live_mic_continuation.py": 42.9,
    "tests/test_meeting_api.py": 41.2,
    "tests/test_web_api_lifecycle.py": 37.0,
    "tests/perf/test_installer_size_autoresearch_profile.py": 32.7,
    "tests/test_tauri_stability_smoke_gates.py": 29.2,
    "tests/test_release_version_invalidation.py": 27.3,
    "tests/test_backend_layered_runtime.py": 27.1,
    "tests/test_hybrid_release_readiness_runner.py": 27.1,
    "tests/test_meeting_finalizer.py": 26.5,
    "tests/test_dictation_insertion_races.py": 20.2,
    "tests/test_installer_research_inventory.py": 20.1,
    "tests/api/test_duplicate_admission.py": 17.7,
    "tests/test_tauri_startup_failure_diagnostics.py": 13.9,
    "tests/api/test_import_duplicates.py": 13.5,
    "tests/test_database_search.py": 11.6,
    "tests/test_local_polishing.py": 11.1,
    "tests/test_meeting_tts_puppeteer_smoke.py": 11.1,
    "tests/test_summary_retry_api.py": 11.1,
    "tests/test_podcast_discovery.py": 10.5,
    "tests/test_meeting_release_matrix_runner.py": 10.3,
    "tests/test_openrouter_checkpoint_cancellation.py": 10.3,
    "tests/test_python_quality_environment.py": 9.7,
    "tests/test_windows_authenticode_gate.py": 9.6,
    "tests/test_release_adaptive_cache_workflow.py": 9.5,
    "tests/data/test_transcript_artifact_store.py": 8.4,
    "tests/perf/test_windows_autoresearch_contract.py": 8.4,
    "tests/test_media_progress.py": 7.5,
    "tests/api/test_meeting_import_routes.py": 7.3,
    "tests/test_web_api_checkpoint_resume.py": 6.6,
    "tests/test_pipeline_stop.py": 6.5,
    "tests/test_outlook_calendar.py": 6.3,
    "tests/data/test_audio_admission_store.py": 6.1,
    "tests/runtime/test_sqlite_guard.py": 6.1,
    "tests/test_meeting_capture.py": 6.1,
    "tests/test_backend_runtime_import_check.py": 5.9,
    "tests/test_azure_long_file_parts.py": 5.8,
    "tests/test_workspace_prune_safety.py": 5.8,
    "tests/test_mp3_audio_parts_manifest.py": 5.7,
    "tests/test_web_api_security.py": 5.7,
    "tests/test_mic_auto_stop_settings.py": 5.6,
    "tests/test_validate_hybrid_release_readiness.py": 5.5,
    "tests/data/test_job_store.py": 5.3,
    "tests/test_release_build_dependency_snapshot.py": 5.2,
    "tests/test_windows_python_toolcache.py": 5.1,
    "tests/test_web_api_job_resume.py": 5.0,
    "tests/test_shard_pytest_suite.py": 4.9,
    "tests/data/test_meeting_import_store.py": 4.8,
    "tests/runtime/test_capture_time_encoder.py": 4.7,
    "tests/test_python314_upgrade_acceptance.py": 4.7,
    "tests/test_recording_hot_path_comparison_runner.py": 4.7,
    "tests/data/test_free_space.py": 4.6,
    "tests/test_config.py": 4.5,
    "tests/test_web_api_provider_audio.py": 4.5,
}
# Mean duration of the files below the four-second cutoff above.
DEFAULT_FILE_WEIGHT_SECONDS = 0.7
# Shard 1 also runs the serial Windows host-profile smoke (~6s wall ≈ 20s 4-worker CPU).
SHARD_1_HOST_PROFILE_OVERHEAD = 20.0


def parse_collected_files(output: str) -> dict[str, int]:
    """Extract ``{file_path: test_count}`` from ``pytest --collect-only -q/-qq`` output."""
    counts: dict[str, int] = defaultdict(int)
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "::" in line:
            file_part = line.split("::", 1)[0].replace("\\", "/")
            if file_part.endswith(".py"):
                counts[file_part] += 1
            continue
        if ": " in line:
            file_part, count_part = line.rsplit(": ", 1)
            normalized = file_part.strip().replace("\\", "/")
            if normalized.endswith(".py") and count_part.strip().isdigit():
                count = int(count_part.strip())
                if count > 0:
                    counts[normalized] += count
    return dict(counts)


def discover_test_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """List test files by pytest's default naming rules without importing them."""
    return sorted(
        path.relative_to(repo_root).as_posix()
        for pattern in ("test_*.py", "*_test.py")
        for path in (repo_root / "tests").rglob(pattern)
    )


def collect_test_file_counts(python_executable: str, repo_root: Path = REPO_ROOT) -> dict[str, int]:
    """Collect the full repository pytest suite without executing tests."""
    env = os.environ.copy()
    env.pop("SCRIBER_RUN_HOST_PROFILE_SMOKE", None)
    result = subprocess.run(
        [python_executable, "-m", "pytest", "--collect-only", "-qq"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise RuntimeError(f"pytest collection failed with exit code {result.returncode}")
    counts = parse_collected_files(result.stdout)
    if not counts:
        raise RuntimeError("pytest collection returned zero test files")
    return counts


def partition_test_files(
    files: list[str],
    shard_count: int,
    *,
    duration_weights: dict[str, float] | None = None,
    shard_headstarts: tuple[float, ...] | None = None,
) -> list[list[str]]:
    """Partition whole test files into ``shard_count`` balanced, deterministic shards."""
    if shard_count < 1:
        raise ValueError("shard_count must be >= 1")
    if not files:
        raise ValueError("files must be non-empty")
    weights = KNOWN_FILE_DURATION_WEIGHTS if duration_weights is None else duration_weights
    if shard_headstarts is None:
        shard_headstarts = (SHARD_1_HOST_PROFILE_OVERHEAD,) + (0.0,) * (shard_count - 1)
    if len(shard_headstarts) != shard_count:
        raise ValueError("shard_headstarts length must equal shard_count")

    # Longest-processing-time-first heuristic with deterministic POSIX-path
    # tie-breaking so every runner computes the exact same partition.
    ordered = sorted(files, key=lambda path: (-weights.get(path, DEFAULT_FILE_WEIGHT_SECONDS), path))
    buckets: list[list[str]] = [[] for _ in range(shard_count)]
    loads = list(shard_headstarts)
    for file_path in ordered:
        target = min(range(shard_count), key=lambda idx: (loads[idx], len(buckets[idx]), idx))
        buckets[target].append(file_path)
        loads[target] += weights.get(file_path, DEFAULT_FILE_WEIGHT_SECONDS)

    for bucket in buckets:
        bucket.sort()

    verify_partition(files, buckets)
    return buckets


def verify_partition(files: list[str], shards: list[list[str]]) -> None:
    """Verify every test file appears in exactly one shard."""
    expected = set(files)
    seen: set[str] = set()
    for shard in shards:
        for file_path in shard:
            if file_path in seen:
                raise RuntimeError(f"Duplicate test file in shard partition: {file_path}")
            if file_path not in expected:
                raise RuntimeError(f"Unknown test file in shard partition: {file_path}")
            seen.add(file_path)
    if seen != expected:
        missing = sorted(expected - seen)
        raise RuntimeError(f"Shard partition missed {len(missing)} test file(s): {missing[:5]}")
    if len(files) >= len(shards) and any(not shard for shard in shards):
        raise RuntimeError("Shard partition produced an empty shard")


def verify_discovery(files: list[str], file_counts: dict[str, int]) -> None:
    """Require the file listing to match pytest's collection so no test can be skipped."""
    difference = sorted(set(files) ^ set(file_counts))
    if difference:
        raise RuntimeError(f"Test file discovery differs from pytest collection: {difference[:5]}")


def run_shard(
    *,
    python_executable: str,
    shard_index: int,
    shard_count: int,
    workers: int,
    junitxml: Path | None,
    verify_only: bool = False,
    repo_root: Path = REPO_ROOT,
) -> int:
    if not 1 <= shard_index <= shard_count:
        raise ValueError(f"shard_index {shard_index} must be between 1 and {shard_count}")
    files = discover_test_files(repo_root)
    selected = partition_test_files(files, shard_count)[shard_index - 1]
    print(f"Pytest shard {shard_index}/{shard_count}: {len(selected)}/{len(files)} files", flush=True)
    if verify_only:
        verify_discovery(files, collect_test_file_counts(python_executable, repo_root=repo_root))
        return 0
    command = [
        python_executable,
        "-m",
        "pytest",
        "-n",
        str(workers),
        "--dist",
        "loadfile",
        "-ra",
    ]
    if junitxml is not None:
        junitxml.parent.mkdir(parents=True, exist_ok=True)
        command.extend(["--junitxml", str(junitxml)])
    command.extend(selected)
    completed = subprocess.run(command, cwd=repo_root, check=False)
    return int(completed.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable, help="Python interpreter used for pytest.")
    parser.add_argument("--shard-index", type=int, required=True, help="1-based shard index.")
    parser.add_argument("--shard-count", type=int, required=True, help="Total number of shards.")
    parser.add_argument("--workers", type=int, default=4, help="pytest-xdist worker count.")
    parser.add_argument("--junitxml", type=Path, default=None, help="Optional JUnit XML output path.")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify the partition and compare it with a full pytest collection without executing tests.",
    )
    args = parser.parse_args()
    return run_shard(
        python_executable=args.python,
        shard_index=args.shard_index,
        shard_count=args.shard_count,
        workers=args.workers,
        junitxml=args.junitxml,
        verify_only=args.verify_only,
    )


if __name__ == "__main__":
    raise SystemExit(main())
