"""A version bump may restage application code, never rebuild unchanged tools.

Exercise the real cache-key writers and version synchronizer in an isolated Git
fixture. No tracked source or output in the active checkout is modified, even
when the rest of the suite runs with xdist.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

import pytest
import yaml
from script_cases import ScriptCase, run_script_cases

from scripts.ci import prepare_python_quality_environment as quality

ROOT = Path(__file__).resolve().parents[1]
KEY_NAMES = {
    "frontend-dependencies.txt",
    "rust-dependencies.txt",
    "rust-release.txt",
    "tauri-app-binary.txt",
    "rust-audio-sidecar.txt",
    "rust-diarization-sidecar.txt",
    "sherpa-onnx-archive.txt",
    "python-dependencies.txt",
    "backend-runtime.txt",
    "backend-sidecar.txt",
}
VERSIONED_APPLICATION_PRODUCTS = {"tauri-app-binary.txt", "backend-sidecar.txt"}
PYTHON_PRODUCTS = {"python-dependencies.txt", "backend-runtime.txt", "backend-sidecar.txt"}
NUMPY_LOCK = "packaging/wheels/numpy-noblas-wheel-lock-v1.json"
LINE_ENDING_INPUTS = ("packaging/scriber-backend.spec", "src/assets/.gitkeep")
VERSION_INPUTS = (
    "src/version.py",
    "Frontend/package.json",
    "Frontend/package-lock.json",
    "Frontend/src-tauri/tauri.conf.json",
)
FLAVORED_OUTPUT = "build/flavored-cache-keys"
AUDIO_INPUTS = (
    "native/scriber-audio-sidecar/Cargo.toml",
    "native/scriber-audio-sidecar/build.rs",
    "native/scriber-localvqe/inputs.json",
    "native/scriber-localvqe/bridge.cpp",
    "native/scriber-localvqe/src/lib.rs",
    "Frontend/src-tauri/src/audio_sidecar.rs",
)
CHANGED_INPUTS = (*AUDIO_INPUTS, NUMPY_LOCK, *LINE_ENDING_INPUTS)


@dataclass(frozen=True)
class ReleaseBaseline:
    root: Path
    keys: Mapping[str, bytes]
    flavored_keys: Mapping[str, bytes]
    originals: Mapping[Path, bytes]


@pytest.fixture(scope="module")
def release_baseline(tmp_path_factory: pytest.TempPathFactory) -> ReleaseBaseline:
    if shutil.which("pwsh") is None:
        pytest.skip("PowerShell 7 is required for release cache-key execution")
    tmp_path = tmp_path_factory.mktemp("release-source")
    # Copy only tracked source/tool inputs, including the locked 6 MB product
    # wheel. No model download, node_modules, venv, target or build tree enters
    # this fixture. Git's index is needed by the backend application enumerator.
    selected = (
        subprocess.run(
            [
                "git",
                "ls-files",
                "-z",
                "--",
                ".node-version",
                "THIRD_PARTY_NOTICES.md",
                "requirements-*.txt",
                ".github/actions",
                ".github/workflows",
                "Frontend",
                "backend_runtime",
                "native",
                "packaging",
                "scripts",
                "src",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .split("\0")
    )
    # Keep the regression runnable before newly added worker/tool sources are
    # staged. These exact leaves never traverse generated native target trees.
    selected.extend(
        [
            "Frontend/src-tauri/crates/scriber-shell-core/Cargo.toml",
            "Frontend/src-tauri/crates/scriber-shell-core/build.rs",
            "Frontend/src-tauri/crates/scriber-shell-core/windows-test-manifest.xml",
            "native/scriber-audio-sidecar/Cargo.toml",
            "native/scriber-audio-sidecar/Cargo.lock",
            "native/scriber-audio-sidecar/build.rs",
            "native/scriber-audio-sidecar/windows-app-manifest.xml",
            "scripts/ci/prepare_python_quality_environment.py",
        ]
    )
    for relative in sorted(set(filter(None, selected))):
        source = ROOT / relative
        assert source.is_file() and not source.is_symlink(), relative
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(["git", "add", "--", "src"], cwd=tmp_path, check=True, capture_output=True)
    keys = _run_keys(tmp_path, "1" * 40, "-FlavoredOutputDir", FLAVORED_OUTPUT)
    flavored = _read_keys(tmp_path / FLAVORED_OUTPUT)
    assert keys.keys() == KEY_NAMES
    originals = {tmp_path / path: (tmp_path / path).read_bytes() for path in (*VERSION_INPUTS, *CHANGED_INPUTS)}
    originals.update({tmp_path / "build/cache-keys" / name: value for name, value in keys.items()})
    return ReleaseBaseline(tmp_path, MappingProxyType(keys), MappingProxyType(flavored), MappingProxyType(originals))


@pytest.fixture
def isolated_release_source(release_baseline: ReleaseBaseline) -> Iterator[ReleaseBaseline]:
    # Each worker owns a separate tree. Keep the same checkout path for both
    # key calculations, even when running an individual parameter in isolation.
    try:
        yield release_baseline
    finally:
        # sync_version also writes package metadata. Restore those inputs and
        # the generated manifests read by hashFiles, even if a writer failed.
        for path, original in release_baseline.originals.items():
            if not path.is_file() or path.read_bytes() != original:
                path.write_bytes(original)


def _read_keys(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.glob("*.txt")}


def _run_keys(root: Path, commit: str, *arguments: str) -> dict[str, bytes]:
    script = ROOT / "tests/fixtures/write_release_test_keys.ps1"
    subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(script), "-SourceCommit", commit, *arguments],
        cwd=root,
        check=True,
        timeout=120,
        env={key: value for key, value in os.environ.items() if key != "GITHUB_OUTPUT"},
    )
    return _read_keys(root / "build/cache-keys")


def _version_bump(root: Path) -> None:
    version = root / "src/version.py"
    source = version.read_text(encoding="utf-8")
    source, count = re.subn(r'^__version__\s*=\s*"[^"]+"', '__version__ = "99.88.77"', source, flags=re.MULTILINE)
    assert count == 1
    version.write_text(source, encoding="utf-8")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME", "GITHUB_OUTPUT")
    }
    subprocess.run(
        [sys.executable, str(root / "scripts/sync_version.py")],
        cwd=root,
        env=environment,
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert json.loads((root / "Frontend/package.json").read_text(encoding="utf-8"))["version"] == "99.88.77"


@pytest.mark.skipif(sys.platform != "win32", reason="The installer uses Windows PowerShell 5.1")
def test_backend_producer_and_packager_share_the_inner_sidecar_key(tmp_path: Path) -> None:
    # The outer workflow fingerprints already agreed in v0.5.167. Exercise
    # the builder itself with names that collate differently on .NET and .NET Framework.
    producer_root = tmp_path / "producer"
    (producer_root / "packaging").mkdir(parents=True)
    for name in ("backend-sidecar-output-contract.json", "quickjs-youtube-runtime-lock-v1.json"):
        shutil.copyfile(ROOT / "packaging" / name, producer_root / "packaging" / name)
    src = producer_root / "src"
    src.mkdir()
    (src / "meeting_store.py").touch()
    (src / "meeting_store_audio.py").touch()
    (src / "version.py").write_bytes(b'__version__ = "1.0.0"\n')
    (src / ".gitkeep").write_bytes(b" \r\n")
    subprocess.run(["git", "init", "--quiet"], cwd=producer_root, check=True)
    subprocess.run(["git", "add", "--", "src"], cwd=producer_root, check=True, capture_output=True)
    media = producer_root / "media"
    media.mkdir()
    for name in ("codec.dll", "codec_extra.dll", "ffmpeg.exe", "ffprobe.exe"):
        (media / name).write_bytes(b"fixture")
    packager_root, updated_root, new_media_root = (
        shutil.copytree(producer_root, tmp_path / name) for name in ("packager", "updated", "new-media")
    )
    (packager_root / "src/.gitkeep").write_bytes(b" \n")
    for root in (updated_root, new_media_root):
        (root / "src/version.py").write_bytes(b'__version__ = "1.0.1"\n')
    (new_media_root / "media/codec.dll").write_bytes(b"changed")

    def keys(shell: str, *roots: Path) -> list[dict[str, str]]:
        results = run_script_cases(
            tmp_path,
            [
                ScriptCase(
                    ROOT / "scripts/build_tauri_backend_sidecar.ps1",
                    {
                        "RepoRoot": str(root),
                        "InspectSidecarKeyForRuntime": "a" * 64,
                        "BundleMediaTools": True,
                        "MediaToolsDir": str(root / "media"),
                    },
                )
                for root in roots
            ],
            shell=shell,
        )
        assert not any(result.failed for result in results), results
        return [json.loads(result.output) for result in results]

    producer, updated, new_media = keys("pwsh", producer_root, updated_root, new_media_root)
    assert keys("powershell.exe", packager_root) == [producer]
    assert updated["applicationLayerKey"] != producer["applicationLayerKey"]
    assert updated["cacheKey"] != producer["cacheKey"]
    assert new_media["applicationLayerKey"] == updated["applicationLayerKey"]
    assert new_media["cacheKey"] != updated["cacheKey"]


def _cache_hash_inputs(root: Path) -> dict[str, tuple[tuple[str, str], ...]]:
    """Read every explicit Actions cache's actual hashFiles input closure."""
    result = {}
    for workflow_path in (root / ".github/workflows").glob("*.yml"):
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        for job_name, job in workflow.get("jobs", {}).items():
            for step in job.get("steps", []):
                if not step.get("uses", "").startswith("actions/cache/"):
                    continue
                key = step.get("with", {}).get("key", "")
                paths = set()
                for expression in re.findall(r"hashFiles\(([^)]+)\)", key):
                    for pattern in re.findall(r"'([^']+)'", expression):
                        paths.update(path for path in root.glob(pattern) if path.is_file())
                result[f"{workflow_path.name}:{job_name}:{step['name']}"] = tuple(
                    (path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
                    for path in sorted(paths)
                )
    return result


def test_version_bump_only_invalidates_application_products_and_keeps_all_dependency_families(
    isolated_release_source: ReleaseBaseline,
) -> None:
    root = isolated_release_source.root
    before = isolated_release_source.keys
    before_quality = quality.cache_key(quality.environment_identity(root))
    before_actions = _cache_hash_inputs(root)
    _version_bump(root)
    after = _run_keys(root, "2" * 40)
    after_quality = quality.cache_key(quality.environment_identity(root))
    after_actions = _cache_hash_inputs(root)

    assert before.keys() == after.keys() == KEY_NAMES
    changed = {name for name in KEY_NAMES if before[name] != after[name]}
    assert changed == VERSIONED_APPLICATION_PRODUCTS
    assert before_quality == after_quality
    assert before_actions.keys() == after_actions.keys()
    for step, before_inputs in before_actions.items():
        paths = {path for path, _digest in before_inputs}
        if paths & {f"build/cache-keys/{name}" for name in VERSIONED_APPLICATION_PRODUCTS}:
            assert before_inputs != after_actions[step], step
        else:
            assert before_inputs == after_actions[step], step

    # A version bump stays visible to packaging and the running backend. The
    # static heavy dependency/runtime keys above remain reusable.
    assert b"file\tsrc/version.py\t" in after["backend-sidecar.txt"]
    assert b"release-runtime\tsource-commit\t" + b"2" * 40 in after["tauri-app-binary.txt"]
    for key in ("rust-release.txt", "tauri-app-binary.txt"):
        for leaf in ("build.rs", "windows-test-manifest.xml"):
            assert f"file\tFrontend/src-tauri/crates/scriber-shell-core/{leaf}\t".encode() in after[key]


def test_changed_inputs_invalidate_exactly_the_products_that_use_them(
    isolated_release_source: ReleaseBaseline,
) -> None:
    root = isolated_release_source.root
    before = isolated_release_source.keys
    # Every manifest lists one row per input, so one run can judge all changes.
    for changed_path in AUDIO_INPUTS:
        changed = root / changed_path
        source = changed.read_text(encoding="utf-8")
        if changed.suffix == ".toml":
            source, count = re.subn(
                r'^version\s*=\s*"[^"]+"', 'version = "99.88.77"', source, count=1, flags=re.MULTILINE
            )
            assert count == 1
        else:
            source += "\n// Regression: changed worker build/source input.\n"
        changed.write_text(source, encoding="utf-8")
    with (root / NUMPY_LOCK).open("ab") as lock:
        lock.write(b"\n ")
    for path in LINE_ENDING_INPUTS:
        original = (root / path).read_bytes()
        lf = original.replace(b"\r\n", b"\n")
        (root / path).write_bytes(lf if lf != original else lf.replace(b"\n", b"\r\n"))
        assert (root / path).read_bytes() != original
    after = _run_keys(root, "1" * 40)

    changed_rows = {}
    for name in KEY_NAMES:
        old_rows, new_rows = (set(keys[name].decode().splitlines()) for keys in (before, after))
        old_paths, new_paths = (
            sorted(row.split("\t")[1] for row in rows) for rows in (old_rows - new_rows, new_rows - old_rows)
        )
        assert old_paths == new_paths
        changed_rows[name] = old_paths
    assert changed_rows["rust-audio-sidecar.txt"] == sorted(AUDIO_INPUTS)
    for name in PYTHON_PRODUCTS:
        assert changed_rows[name] == [NUMPY_LOCK]
        assert b"packaging/wheels/numpy-2.5.5+scriber.noblas.1-cp315-cp315-win_amd64.whl" in after[name]
    assert {name for name, paths in changed_rows.items() if NUMPY_LOCK in paths} == PYTHON_PRODUCTS
    for name in ("backend-runtime.txt", "backend-sidecar.txt"):
        assert b"scripts/validate_numpy_noblas_wheel.py" in after[name]
    # The line-ending changes left no trace, although both files are inputs.
    assert b"packaging/scriber-backend.spec" in after["backend-runtime.txt"]
    assert b"src/assets/.gitkeep" in after["backend-sidecar.txt"]


def test_release_cache_key_files_are_lf_utf8_without_bom(release_baseline: ReleaseBaseline) -> None:
    for content in release_baseline.keys.values():
        assert not content.startswith(b"\xef\xbb\xbf")
        assert b"\r" not in content
        assert content.endswith(b"\n")


def test_runtime_flavor_and_jit_invalidate_only_python_product_cache_keys(release_baseline: ReleaseBaseline) -> None:
    def written(keys: Mapping[str, bytes]) -> dict[str, list[bytes]]:
        # Only the default run was finalized with release-runtime rows.
        return {
            name: [row for row in content.splitlines() if not row.startswith(b"release-runtime\t")]
            for name, content in keys.items()
        }

    default, clang_jit = written(release_baseline.keys), written(release_baseline.flavored_keys)
    assert default.keys() == clang_jit.keys() == KEY_NAMES
    assert {name for name in default if default[name] != clang_jit[name]} == PYTHON_PRODUCTS
    assert b"parameter\tpython-runtime-flavor\tClangPgo" in clang_jit["python-dependencies.txt"]
    assert b"parameter\tpython-jit-mode\tEnabled" in clang_jit["python-dependencies.txt"]
