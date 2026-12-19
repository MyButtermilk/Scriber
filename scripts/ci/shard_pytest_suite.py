"""Deterministically shard the pytest suite by whole test files.

Each shard discovers the exact pytest collection for the repository, groups
collected node IDs by their file path (preserving ``--dist loadfile`` isolation),
balances files across ``shard_count`` buckets by test count with deterministic
path tie-breaking, verifies that the partition is complete and pairwise disjoint,
and runs pytest on the requested shard.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Measured Windows hosted-runner per-file test CPU durations (seconds, from
# Hybrid PR Checks JUnit XMLs on windows-latest, 2026-12-19) so LPT sharding
# balances wall-clock runtime instead of raw test count.
KNOWN_FILE_DURATION_WEIGHTS: dict[str, float] = {
    "tests/perf/test_installer_size_autoresearch_profile.py": 56.7,
    "tests/test_web_api_jobs.py": 54.4,
    "tests/data/test_meeting_store.py": 53.8,
    "tests/test_hybrid_release_readiness_runner.py": 44.7,
    "tests/test_meeting_api.py": 44.0,
    "tests/test_live_mic_continuation.py": 40.5,
    "tests/test_web_api_lifecycle.py": 39.7,
    "tests/test_windows_authenticode_gate.py": 32.7,
    "tests/test_podcasts.py": 29.9,
    "tests/test_backend_layered_runtime.py": 27.5,
    "tests/test_release_version_invalidation.py": 24.9,
    "tests/test_installer_research_inventory.py": 23.8,
    "tests/test_tauri_stability_smoke_gates.py": 23.2,
    "tests/test_meeting_finalizer.py": 22.2,
    "tests/api/test_import_duplicates.py": 18.8,
    "tests/test_dictation_insertion_races.py": 16.7,
    "tests/api/test_duplicate_admission.py": 15.7,
    "tests/test_local_polishing.py": 15.4,
    "tests/test_meeting_release_matrix_runner.py": 14.8,
    "tests/test_workspace_prune_safety.py": 13.8,
    "tests/data/test_transcript_artifact_store.py": 12.8,
    "tests/test_meeting_tts_puppeteer_smoke.py": 12.0,
    "tests/test_azure_checkpoint_cancellation.py": 11.9,
    "tests/test_openrouter_checkpoint_cancellation.py": 11.6,
    "tests/test_podcast_discovery.py": 10.8,
    "tests/perf/test_app_ux_evidence_contract.py": 10.7,
    "tests/test_summary_retry_api.py": 10.6,
    "tests/test_web_api_provider_audio.py": 10.4,
    "tests/perf/test_windows_autoresearch_contract.py": 10.3,
    "tests/test_media_progress.py": 10.2,
    "tests/api/test_meeting_import_routes.py": 8.8,
    "tests/runtime/test_sqlite_guard.py": 8.7,
    "tests/test_database_search.py": 8.5,
    "tests/test_release_adaptive_cache_workflow.py": 8.4,
    "tests/data/test_meeting_import_store.py": 8.2,
    "tests/test_outlook_calendar.py": 8.1,
    "tests/test_validate_numpy_noblas_wheel.py": 7.8,
    "tests/test_azure_long_file_parts.py": 7.6,
    "tests/test_tauri_startup_failure_diagnostics.py": 7.5,
    "tests/test_python_quality_environment.py": 7.4,
    "tests/test_web_api_job_resume.py": 7.3,
    "tests/test_meeting_capture.py": 7.2,
    "tests/test_openrouter_audio_parts.py": 7.2,
    "tests/data/test_audio_admission_store.py": 7.2,
    "tests/test_local_polishing_web_api.py": 7.0,
    "tests/test_web_api_security.py": 6.6,
    "tests/test_web_api_hot_path_metrics.py": 6.1,
    "tests/data/test_job_store.py": 6.1,
    "tests/test_release_build_dependency_snapshot.py": 6.0,
    "tests/test_maintenance_shutdown.py": 5.8,
    "tests/test_podcast_tls.py": 5.4,
    "tests/test_frozen_development_pruning.py": 5.3,
    "tests/test_backend_runtime_import_check.py": 5.2,
    "tests/test_recording_hot_path_comparison_runner.py": 5.0,
    "tests/test_validate_hybrid_release_readiness.py": 4.9,
    "tests/test_python314_upgrade_acceptance.py": 4.7,
    "tests/test_meeting_audio_retention.py": 4.5,
    "tests/test_shard_pytest_suite.py": 4.5,
    "tests/test_web_api_checkpoint_resume.py": 4.5,
    "tests/test_file_job_diagnostics.py": 4.4,
}
DEFAULT_TEST_WEIGHT_SECONDS = 0.06
MIN_FILE_WEIGHT_SECONDS = 0.25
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
    file_counts: dict[str, int],
    shard_count: int,
    *,
    duration_weights: dict[str, float] | None = None,
    shard_headstarts: tuple[float, ...] | None = None,
) -> list[list[str]]:
    """Partition whole test files into ``shard_count`` balanced, deterministic shards."""
    if shard_count < 1:
        raise ValueError("shard_count must be >= 1")
    if not file_counts:
        raise ValueError("file_counts must be non-empty")

    use_duration_weights = duration_weights is not None or any(
        path in KNOWN_FILE_DURATION_WEIGHTS for path in file_counts
    )
    active_weights = KNOWN_FILE_DURATION_WEIGHTS if duration_weights is None else duration_weights

    def _file_weight(file_path: str, count: int) -> float:
        if use_duration_weights:
            known = active_weights.get(file_path)
            if known is not None:
                return float(known)
            return max(MIN_FILE_WEIGHT_SECONDS, count * DEFAULT_TEST_WEIGHT_SECONDS)
        return float(count)

    # Longest-processing-time-first heuristic using measured duration weights
    # (or test count for synthetic/unweighted suites), with deterministic
    # POSIX-path tie-breaking so every runner computes the exact same partition.
    weighted_items = [(file_path, _file_weight(file_path, count)) for file_path, count in file_counts.items()]
    ordered = sorted(weighted_items, key=lambda item: (-item[1], item[0]))
    buckets: list[list[str]] = [[] for _ in range(shard_count)]
    if shard_headstarts is not None:
        if len(shard_headstarts) != shard_count:
            raise ValueError("shard_headstarts length must equal shard_count")
        loads = [float(value) for value in shard_headstarts]
    elif use_duration_weights and shard_count > 1:
        loads = [SHARD_1_HOST_PROFILE_OVERHEAD] + [0.0] * (shard_count - 1)
    else:
        loads = [0.0] * shard_count

    for file_path, weight in ordered:
        target = min(range(shard_count), key=lambda idx: (loads[idx], len(buckets[idx]), idx))
        buckets[target].append(file_path)
        loads[target] += weight

    for bucket in buckets:
        bucket.sort()

    verify_partition(file_counts, buckets)
    return buckets


def verify_partition(file_counts: dict[str, int], shards: list[list[str]]) -> None:
    """Verify every collected file appears in exactly one shard with exact test-count parity."""
    seen: set[str] = set()
    total_tests = 0
    for shard in shards:
        for file_path in shard:
            if file_path in seen:
                raise RuntimeError(f"Duplicate test file in shard partition: {file_path}")
            if file_path not in file_counts:
                raise RuntimeError(f"Unknown test file in shard partition: {file_path}")
            seen.add(file_path)
            total_tests += file_counts[file_path]

    expected_files = set(file_counts)
    if seen != expected_files:
        missing = sorted(expected_files - seen)
        raise RuntimeError(f"Shard partition missed {len(missing)} test file(s): {missing[:5]}")
    expected_tests = sum(file_counts.values())
    if total_tests != expected_tests:
        raise RuntimeError(f"Shard partition test count mismatch: {total_tests} != {expected_tests}")
    if len(file_counts) >= len(shards) and any(not shard for shard in shards):
        raise RuntimeError("Shard partition produced an empty shard")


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
    file_counts = collect_test_file_counts(python_executable, repo_root=repo_root)
    shards = partition_test_files(file_counts, shard_count)
    selected = shards[shard_index - 1]
    selected_tests = sum(file_counts[path] for path in selected)
    total_tests = sum(file_counts.values())
    print(
        f"Pytest shard {shard_index}/{shard_count}: "
        f"{len(selected)}/{len(file_counts)} files, {selected_tests}/{total_tests} collected tests"
    )
    if verify_only:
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
    parser.add_argument("--python", default=sys.executable, help="Python interpreter used for collection and pytest.")
    parser.add_argument("--shard-index", type=int, required=True, help="1-based shard index.")
    parser.add_argument("--shard-count", type=int, required=True, help="Total number of shards.")
    parser.add_argument("--workers", type=int, default=4, help="pytest-xdist worker count.")
    parser.add_argument("--junitxml", type=Path, default=None, help="Optional JUnit XML output path.")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Collect and verify partition completeness/disjointness without executing tests.",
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
