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


def partition_test_files(file_counts: dict[str, int], shard_count: int) -> list[list[str]]:
    """Partition whole test files into ``shard_count`` balanced, deterministic shards."""
    if shard_count < 1:
        raise ValueError("shard_count must be >= 1")
    if not file_counts:
        raise ValueError("file_counts must be non-empty")

    # Longest-processing-time-first heuristic using per-file test count as weight,
    # with deterministic POSIX-path tie-breaking so every runner computes the
    # exact same partition.
    ordered = sorted(file_counts.items(), key=lambda item: (-item[1], item[0]))
    buckets: list[list[str]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count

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
