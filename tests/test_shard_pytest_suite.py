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


def test_partition_is_deterministic_disjoint_and_complete() -> None:
    files = [f"tests/test_{index}.py" for index in range(9)]
    first = sharder.partition_test_files(files, 4, shard_headstarts=(0.0,) * 4)

    assert first == sharder.partition_test_files(files[::-1], 4, shard_headstarts=(0.0,) * 4)
    assert sorted(path for shard in first for path in shard) == files
    assert all(first)


def test_verify_partition_rejects_duplicates_missing_files_and_empty_shards() -> None:
    files = ["tests/test_a.py", "tests/test_b.py"]
    with pytest.raises(RuntimeError, match="Duplicate"):
        sharder.verify_partition(files, [["tests/test_a.py"], ["tests/test_a.py", "tests/test_b.py"]])
    with pytest.raises(RuntimeError, match="missed"):
        sharder.verify_partition(files, [["tests/test_a.py"], []])
    with pytest.raises(RuntimeError, match="empty shard"):
        sharder.verify_partition(files, [["tests/test_a.py", "tests/test_b.py"], []])
    with pytest.raises(RuntimeError, match="Unknown"):
        sharder.verify_partition(files, [["tests/test_a.py"], ["tests/test_b.py", "tests/test_extra.py"]])


def test_partition_balances_by_duration_weights_and_shard_headstarts() -> None:
    weights = {
        "tests/test_slow_a.py": 50.0,
        "tests/test_slow_b.py": 45.0,
        "tests/test_fast_big.py": 5.0,
        "tests/test_fast_small.py": 1.0,
    }
    shards = sharder.partition_test_files(list(weights), 2, duration_weights=weights, shard_headstarts=(20.0, 0.0))
    # The slowest file goes to shard 2 (0.0 headstart), the second-slowest goes to shard 1 (20.0 headstart).
    assert "tests/test_slow_a.py" in shards[1]
    assert "tests/test_slow_b.py" in shards[0]


def test_discovery_must_match_pytest_collection() -> None:
    sharder.verify_discovery(["tests/test_a.py"], {"tests/test_a.py": 1})
    with pytest.raises(RuntimeError, match="test_hidden"):
        sharder.verify_discovery(["tests/test_a.py"], {"tests/test_a.py": 1, "tests/test_hidden.py": 2})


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
