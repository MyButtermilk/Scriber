from __future__ import annotations

import sys
from pathlib import Path

import pytest

from scripts.ci import shard_pytest_suite as sharder


def test_parse_collected_files_aggregates_counts_per_file_with_posix_paths() -> None:
    node_output = "\n".join(
        [
            r"tests\test_alpha.py::test_one",
            r"tests\test_alpha.py::test_two",
            "tests/sub/test_beta.py::TestSuite::test_case[param]",
            "",
            "3 tests collected in 0.42s",
        ]
    )
    assert sharder.parse_collected_files(node_output) == {
        "tests/test_alpha.py": 2,
        "tests/sub/test_beta.py": 1,
    }

    summary_output = "\n".join(
        [
            r"tests\test_alpha.py: 2",
            "tests/sub/test_beta.py: 1",
            "tests/test_empty.py: 0",
        ]
    )
    assert sharder.parse_collected_files(summary_output) == {
        "tests/test_alpha.py": 2,
        "tests/sub/test_beta.py": 1,
    }


def test_partition_test_files_balances_deterministically_with_exact_parity() -> None:
    counts = {
        "tests/test_heavy.py": 100,
        "tests/test_medium_a.py": 60,
        "tests/test_medium_b.py": 55,
        "tests/test_small_a.py": 20,
        "tests/test_small_b.py": 15,
        "tests/test_tiny.py": 5,
    }
    first = sharder.partition_test_files(counts, 2)
    second = sharder.partition_test_files(dict(reversed(list(counts.items()))), 2)

    assert first == second
    assert len(first) == 2
    assert set(first[0]).isdisjoint(first[1])
    assert set(first[0]) | set(first[1]) == set(counts)
    loads = [sum(counts[path] for path in shard) for shard in first]
    assert sum(loads) == sum(counts.values())
    assert abs(loads[0] - loads[1]) <= 15


def test_verify_partition_rejects_duplicates_missing_files_and_empty_shards() -> None:
    counts = {"tests/test_a.py": 3, "tests/test_b.py": 2}
    with pytest.raises(RuntimeError, match="Duplicate"):
        sharder.verify_partition(counts, [["tests/test_a.py"], ["tests/test_a.py", "tests/test_b.py"]])
    with pytest.raises(RuntimeError, match="missed"):
        sharder.verify_partition(counts, [["tests/test_a.py"], []])
    with pytest.raises(RuntimeError, match="empty shard"):
        sharder.verify_partition(counts, [["tests/test_a.py", "tests/test_b.py"], []])
    with pytest.raises(RuntimeError, match="Unknown"):
        sharder.verify_partition(counts, [["tests/test_a.py"], ["tests/test_b.py", "tests/test_extra.py"]])


def test_partition_test_files_balances_by_duration_weights_and_shard_headstarts() -> None:
    counts = {
        "tests/test_slow_a.py": 10,
        "tests/test_slow_b.py": 10,
        "tests/test_fast_big.py": 200,
        "tests/test_fast_small.py": 20,
    }
    weights = {
        "tests/test_slow_a.py": 50.0,
        "tests/test_slow_b.py": 45.0,
        "tests/test_fast_big.py": 5.0,
        "tests/test_fast_small.py": 1.0,
    }
    shards = sharder.partition_test_files(counts, 2, duration_weights=weights, shard_headstarts=(20.0, 0.0))
    assert len(shards) == 2
    assert set(shards[0]).isdisjoint(shards[1])
    assert set(shards[0]) | set(shards[1]) == set(counts)
    # The slowest file goes to shard 2 (0.0 headstart), the second-slowest goes to shard 1 (20.0 headstart).
    assert "tests/test_slow_a.py" in shards[1]
    assert "tests/test_slow_b.py" in shards[0]


def test_real_repository_collection_verifies_four_shard_partition() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    exit_code = sharder.run_shard(
        python_executable=sys.executable,
        shard_index=1,
        shard_count=4,
        workers=4,
        junitxml=None,
        verify_only=True,
        repo_root=repo_root,
    )
    assert exit_code == 0
