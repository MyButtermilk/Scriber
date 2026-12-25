from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from backend_runtime.contract import (
    APPLICATION_EXTERNAL_IMPORT_ROOTS,
    RUNTIME_CONTRACT_NAME,
    RUNTIME_CONTRACT_REVISION,
    RUNTIME_REQUIRED_IMPORTS,
)
from backend_runtime.launcher import (
    BYTECODE_CACHE_DIRECTORY_NAME,
    LayerValidationError,
    _enable_bytecode_cache,
    validate_application_layer,
    validate_runtime_layer,
)
from scripts.stage_backend_application_layer import stage_application_layer, validate_staged_application_layer

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_KEY = "a" * 64


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_runtime_manifest(runtime_root: Path, executable: Path) -> dict[str, object]:
    manifest: dict[str, object] = {
        "schemaVersion": 1,
        "name": "scriber-backend-runtime-layer",
        "cacheKey": RUNTIME_KEY,
        "runtimeContract": {
            "name": RUNTIME_CONTRACT_NAME,
            "revision": RUNTIME_CONTRACT_REVISION,
        },
        "executable": {
            "sha256": _sha256(executable),
            "length": executable.stat().st_size,
        },
        "content": {
            "fileCount": 1,
            "treeSha256": "c" * 64,
            "files": [
                {
                    "path": executable.name,
                    "length": executable.stat().st_size,
                    "sha256": _sha256(executable),
                }
            ],
        },
    }
    (runtime_root / "runtime-layer-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


@pytest.fixture(scope="module")
def staged_runtime(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, dict[str, object]]:
    runtime_root = tmp_path_factory.mktemp("layered") / "scriber-backend"
    runtime_root.mkdir()
    executable = runtime_root / "scriber-backend.exe"
    executable.write_bytes(b"stable-frozen-runtime")
    runtime_manifest = _write_runtime_manifest(runtime_root, executable)
    stage_application_layer(REPO_ROOT, runtime_root, runtime_cache_key=RUNTIME_KEY)
    return runtime_root, executable, runtime_manifest


@pytest.fixture
def layered_runtime(staged_runtime):
    """Share one staged layer. Tests may change web_api.py or add gemini_transcribe.py."""
    yield staged_runtime
    source = staged_runtime[0] / "app" / "src"
    (source / "web_api.py").write_bytes((REPO_ROOT / "src" / "web_api.py").read_bytes())
    (source / "gemini_transcribe.py").unlink(missing_ok=True)


def test_application_layer_is_physical_complete_and_bound_to_runtime(layered_runtime) -> None:
    runtime_root, executable, expected_runtime = layered_runtime

    runtime_manifest = validate_runtime_layer(runtime_root, executable_path=executable)
    app_manifest = validate_application_layer(runtime_root, runtime_manifest)

    assert runtime_manifest == expected_runtime
    assert app_manifest["runtimeCacheKey"] == RUNTIME_KEY
    assert app_manifest["entryPoint"] == "src.backend_worker:main"
    assert (runtime_root / "app" / "src" / "web_api.py").is_file()
    assert (runtime_root / "app" / "scripts" / "check_backend_runtime_imports.py").is_file()
    assert not any("__pycache__" in path.parts for path in (runtime_root / "app").rglob("*"))
    assert not any(path.suffix in {".pyc", ".pyo"} for path in (runtime_root / "app").rglob("*"))


def test_nsis_overlay_removes_retired_application_module_before_runtime_validation(
    tmp_path: Path, layered_runtime
) -> None:
    runtime_root, _, runtime_manifest = layered_runtime
    retired = runtime_root / "app" / "src" / "gemini_transcribe.py"
    retired.write_text("# Legacy v0.5.98 application module\n", encoding="utf-8")
    sentinel = tmp_path / "user-data.txt"
    sentinel.write_text("preserved", encoding="utf-8")
    with pytest.raises(LayerValidationError, match="unlisted or missing"):
        validate_application_layer(runtime_root, runtime_manifest)

    hooks = (REPO_ROOT / "Frontend/src-tauri/windows/installer-hooks.nsh").read_text(encoding="utf-8")
    paths = re.findall(r'^\s*Delete "\$INSTDIR\\backend\\app\\([^"\r\n]+)"', hooks, re.MULTILINE)
    for relative in paths:
        assert not any(part in relative for part in ("*", "?", ".."))
        (runtime_root / "app" / Path(relative.replace("\\", "/"))).unlink(missing_ok=True)

    validate_application_layer(runtime_root, runtime_manifest)
    assert sentinel.read_text(encoding="utf-8") == "preserved"


def test_application_layer_rejects_tampering(layered_runtime) -> None:
    runtime_root, executable, _runtime_manifest = layered_runtime
    runtime_manifest = validate_runtime_layer(runtime_root, executable_path=executable)
    web_api = runtime_root / "app" / "src" / "web_api.py"
    web_api.write_text(web_api.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

    with pytest.raises(LayerValidationError, match="checksum|length"):
        validate_application_layer(runtime_root, runtime_manifest)


def test_application_layer_rejects_another_runtime_generation(layered_runtime) -> None:
    runtime_root, _executable, runtime_manifest = layered_runtime

    with pytest.raises(LayerValidationError, match="do not match"):
        validate_application_layer(runtime_root, {**runtime_manifest, "cacheKey": "b" * 64})


def test_physical_application_import_check_is_repeatable_without_bytecode(
    tmp_path: Path,
) -> None:
    runtime_root = tmp_path / "scriber-backend"
    runtime_root.mkdir()
    _write_runtime_manifest(runtime_root, Path(sys.executable))
    stage_application_layer(REPO_ROOT, runtime_root, runtime_cache_key=RUNTIME_KEY)
    # Installed packages keep their own bytecode. Without this, the empty cache
    # below recompiles all of site-packages, which takes most of a minute.
    command = """
import importlib._bootstrap_external as loader, sys
from pathlib import Path
from backend_runtime.launcher import launch_application

runtime_root = Path(sys.argv[1])
application = str(runtime_root.resolve() / "app").casefold()
redirected = loader.cache_from_source

def cache_from_source(path, *args, **kwargs):
    if str(path).casefold().startswith(application):
        return redirected(path, *args, **kwargs)
    prefix, sys.pycache_prefix = sys.pycache_prefix, None
    try:
        return redirected(path, *args, **kwargs)
    finally:
        sys.pycache_prefix = prefix

loader.cache_from_source = cache_from_source
sys.argv = ["scriber-backend", "--runtime-import-check"]
raise SystemExit(launch_application(runtime_root))
"""
    env = os.environ.copy()
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    data_dir = tmp_path / "data"
    cache_root = data_dir / BYTECODE_CACHE_DIRECTORY_NAME
    stale = cache_root / ("0" * 24)
    stale.mkdir(parents=True)
    (cache_root / "unrelated").mkdir()
    env["SCRIBER_DATA_DIR"] = str(data_dir)

    for _attempt in range(2):
        result = subprocess.run(
            [sys.executable, "-c", command, str(runtime_root)],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=90,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        validate_staged_application_layer(
            runtime_root,
            runtime_cache_key=RUNTIME_KEY,
        )

    assert not any(
        path.name == "__pycache__" or path.suffix in {".pyc", ".pyo"} for path in (runtime_root / "app").rglob("*")
    )
    # Compiled modules live beside the user data, bound to this exact manifest.
    key = _sha256(runtime_root / "app" / "app-layer-manifest.json")[:24]
    assert {path.name for path in cache_root.iterdir()} == {key, "unrelated"}
    assert any(path.name.startswith("backend_worker.") for path in (cache_root / key).rglob("*.pyc"))


def test_bytecode_cache_is_optional(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / "app-layer-manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)

    # First run: the application itself creates and migrates the data directory.
    data_dir = tmp_path / "data"
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data_dir))
    assert _enable_bytecode_cache(app_root) is None
    assert not data_dir.exists()

    data_dir.mkdir()
    (data_dir / BYTECODE_CACHE_DIRECTORY_NAME).write_text("not a directory", encoding="utf-8")
    assert _enable_bytecode_cache(app_root) is None
    assert sys.pycache_prefix is None
    assert sys.dont_write_bytecode is True


@pytest.fixture(scope="module")
def application_imports() -> set[str]:
    modules: set[str] = set()
    for source in (REPO_ROOT / "src").rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8-sig"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module)
    return modules


def test_src_external_imports_are_explicit_runtime_dependencies(application_imports) -> None:
    roots = {module.split(".", 1)[0] for module in application_imports}

    external = (
        roots
        - set(sys.stdlib_module_names)
        - {
            "backend_runtime",
            "src",
            "scripts",
        }
    )
    declared = set(APPLICATION_EXTERNAL_IMPORT_ROOTS)
    assert external <= declared, f"Undeclared application imports: {sorted(external - declared)}"
    assert all(root != "google" for root in APPLICATION_EXTERNAL_IMPORT_ROOTS)


def test_direct_pipecat_imports_use_exact_frozen_runtime_modules(application_imports) -> None:
    """Every direct Pipecat module import must exist in the frozen boundary.

    The broader external-root test intentionally sees only ``pipecat``.  This
    exact-module parity check prevents a valid application import such as
    ``pipecat.transports.base_input`` from being absent in the PyInstaller
    runtime while a nearby module happens to be frozen.
    """

    direct_modules = {module for module in application_imports if module.startswith("pipecat.")}
    frozen_modules = {module for module, _reason in RUNTIME_REQUIRED_IMPORTS}
    missing = direct_modules - frozen_modules
    assert not missing, f"Direct Pipecat imports absent from frozen runtime: {sorted(missing)}"
    assert "pipecat.transports.base_input" in direct_modules


def test_pipeline_provider_wrappers_are_static_lazy_imports_for_packaging() -> None:
    """Keep provider wrappers lazy without hiding them from PyInstaller analysis."""

    expected_modules = {
        "src.assemblyai_async_stt",
        "src.azure_mai_stt",
        "src.cloud_async_stt",
        "src.gladia_stt",
        "src.mistral_stt",
        "src.modulate_stt",
        "src.smallest_stt",
    }
    pipeline_files = [REPO_ROOT / "src" / "pipeline.py", *sorted((REPO_ROOT / "src").glob("pipeline_*.py"))]
    trees = [ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path)) for path in pipeline_files]
    static_imports = {
        node.module
        for tree in trees
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
    }
    module_level_imports = {
        node.module
        for tree in trees
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
    }

    assert expected_modules <= static_imports
    assert expected_modules.isdisjoint(module_level_imports)


def test_application_layer_stages_only_tracked_files(tmp_path: Path) -> None:
    untracked = REPO_ROOT / "src" / "local-release-secret.env"
    assert not untracked.exists()
    untracked.write_text("SECRET=must-not-ship\n", encoding="utf-8")
    try:
        runtime_root = tmp_path / "scriber-backend"
        runtime_root.mkdir()
        manifest = stage_application_layer(
            REPO_ROOT,
            runtime_root,
            runtime_cache_key=RUNTIME_KEY,
        )
    finally:
        untracked.unlink(missing_ok=True)

    paths = {entry["path"] for entry in manifest["files"]}
    assert "src/local-release-secret.env" not in paths
    assert not (runtime_root / "app" / "src" / "local-release-secret.env").exists()


def test_pyinstaller_spec_freezes_launcher_and_not_first_party_application() -> None:
    spec = (REPO_ROOT / "packaging" / "scriber-backend.spec").read_text(encoding="utf-8")
    excludes = spec.split("excludes=[", 1)[1].split("],\n    noarchive", 1)[0]

    assert '[str(repo_root / "backend_runtime" / "launcher.py")]' in spec
    assert "RUNTIME_REQUIRED_IMPORTS" in spec
    assert '"src",' in excludes
    assert '"scripts",' in excludes
    assert 'repo_root / "src" / "backend_worker.py"' not in spec
    assert '"src.' not in spec


def test_numpy_product_overlay_is_validated_safe_fail_closed_and_pyinstaller_scoped() -> None:
    builder = (REPO_ROOT / "scripts" / "build_tauri_backend_sidecar.ps1").read_text(encoding="utf-8")
    spec = (REPO_ROOT / "packaging" / "scriber-backend.spec").read_text(encoding="utf-8")
    overlay_function = builder.split("function New-ValidatedNumPyPyInstallerOverlay", 1)[1].split(
        "function Invoke-TimedStep", 1
    )[0]
    pyinstaller_block = builder.split('Invoke-TimedStep -Label "pyinstaller-build"', 1)[1].split(
        'Invoke-TimedStep -Label "frozen-runtime-layer-check"', 1
    )[0]

    assert "scripts\\validate_numpy_noblas_wheel.py" in overlay_function
    assert "--lock $lockPath" in overlay_function
    assert "--wheel $wheelPath" in overlay_function
    assert "--extract-to $stagingRoot" in overlay_function
    assert "-Root $BuildWorkRoot" in overlay_function
    assert "$safeExtractProgram" not in overlay_function

    for variable in (
        "SCRIBER_NUMPY_WHEEL_PATH",
        "SCRIBER_NUMPY_OVERLAY_ROOT",
        "PYTHONPATH",
    ):
        assert f"$env:{variable} =" in pyinstaller_block
        assert f"Remove-Item Env:{variable}" in pyinstaller_block
    assert "$env:PYTHONPATH = $script:NumPyPyInstallerOverlay.OverlayRoot" in pyinstaller_block
    assert "-m pip install" not in overlay_function

    assert 'numpy_version = str(numpy_artifact["version"])' in spec
    assert 'numpy_artifact.get("pythonTag") != "cp315"' in spec
    assert 'numpy_artifact.get("abiTag") != "cp315"' in spec
    assert 'os.environ.get("SCRIBER_NUMPY_WHEEL_PATH")' in spec
    assert 'os.environ.get("SCRIBER_NUMPY_OVERLAY_ROOT")' in spec
    assert "numpy_wheel_path != expected_numpy_wheel" in spec
    assert "numpy_origin.is_relative_to(numpy_overlay_root)" in spec
    assert "numpy_distribution.version != numpy_version" in spec
    assert "numpy_distribution_root.is_relative_to(numpy_overlay_root)" in spec
    assert 'numpy_metadata_datas = copy_metadata("numpy")' in spec
    assert "Path(numpy_metadata_source).resolve() != expected_numpy_dist_info" in spec
    assert 'numpy_metadata_prefix + "METADATA" not in analysis_data_destinations' in spec
    assert 'destination.startswith(numpy_metadata_prefix + "licenses/")' in spec
    assert 'destination.startswith("numpy-2.5.5.dist-info/")' in spec
    assert "pathex=[str(numpy_overlay_root)," in spec


def test_runtime_cache_key_source_excludes_application_code() -> None:
    script = (REPO_ROOT / "scripts" / "ci" / "write_release_cache_keys.ps1").read_text(encoding="utf-8")
    dependency_block = script.split("$pythonDependencyEntries = New-EntryList", 1)[1].split(
        'Write-KeyFile -Name "python-dependencies.txt"', 1
    )[0]
    runtime_block = script.split("$backendRuntimeEntries = New-EntryList", 1)[1].split(
        'Write-KeyFile -Name "backend-runtime.txt"', 1
    )[0]
    application_block = script.split("$backendEntries = New-EntryList", 1)[1]

    assert '"backend_runtime"' in runtime_block
    assert "$pythonDependencyEntries" in runtime_block
    assert '"requirements-base.txt"' in dependency_block
    assert '"requirements-release-constraints.txt"' in dependency_block
    assert '"packaging/cpython-windows-runtime-input-lock-v1.json"' in dependency_block
    assert "$numpyWheelRelativePath" in dependency_block
    assert "cp315-cp315-win_amd64" in script
    assert '"packaging/wheels/numpy-noblas-wheel-lock-v1.json"' in dependency_block
    assert "python-runtime-flavor" in dependency_block
    assert "python-jit-mode" in dependency_block
    assert '"scripts/validate_numpy_noblas_wheel.py"' in runtime_block
    assert '"src"' not in runtime_block
    assert 'Add-GitTrackedEntries -Entries $backendEntries -Paths @("src")' in application_block
    assert '"scripts/stage_backend_application_layer.py"' in application_block


def test_backend_runtime_has_no_nltk_punkt_build_inputs() -> None:
    # Pipecat 1.12+ segments sentences with sentencex rules embedded in its
    # wheel, so the frozen backend neither prepares nor bundles NLTK data.
    builder = (REPO_ROOT / "scripts" / "build_tauri_backend_sidecar.ps1").read_text(encoding="utf-8")
    cache_script = (REPO_ROOT / "scripts" / "ci" / "write_release_cache_keys.ps1").read_text(encoding="utf-8")
    spec = (REPO_ROOT / "packaging" / "scriber-backend.spec").read_text(encoding="utf-8")

    for text in (builder, cache_script, spec):
        assert "nltk" not in text.lower()
        assert "punkt" not in text.lower()
    assert '"sentencex",' in spec
    assert not (REPO_ROOT / "packaging" / "nltk-punkt-tab-lock-v1.json").exists()
    assert not (REPO_ROOT / "scripts" / "prepare_nltk_punkt_data.py").exists()


def test_application_layer_rejects_same_length_tampering_in_parallel_hash_pass(layered_runtime) -> None:
    runtime_root, executable, _runtime_manifest = layered_runtime
    runtime_manifest = validate_runtime_layer(runtime_root, executable_path=executable)
    target = runtime_root / "app" / "src" / "web_api.py"
    original = target.read_bytes()
    flipped = bytes([original[0] ^ 0x01]) + original[1:]
    assert len(flipped) == len(original)
    target.write_bytes(flipped)

    with pytest.raises(LayerValidationError, match="checksum mismatch"):
        validate_application_layer(runtime_root, runtime_manifest)


def test_application_layer_rejects_missing_file_in_scandir_validation(layered_runtime) -> None:
    runtime_root, executable, _runtime_manifest = layered_runtime
    runtime_manifest = validate_runtime_layer(runtime_root, executable_path=executable)
    (runtime_root / "app" / "src" / "web_api.py").unlink()

    with pytest.raises(LayerValidationError, match="missing"):
        validate_application_layer(runtime_root, runtime_manifest)


def test_startup_mimetypes_warmup_matches_synchronous_init() -> None:
    from backend_runtime.startup_warmups import start_startup_warmups, wait_for_mimetypes_warmup

    code = (
        "import hashlib, json, mimetypes; "
        "mimetypes.init(); "
        "print(hashlib.sha256(json.dumps(sorted(mimetypes.types_map.items())).encode()).hexdigest())"
    )
    baseline = subprocess.check_output([sys.executable, "-c", code], text=True).strip()

    warm_code = (
        "import hashlib, json, mimetypes; "
        "from backend_runtime.startup_warmups import start_startup_warmups, wait_for_mimetypes_warmup; "
        "start_startup_warmups(); wait_for_mimetypes_warmup(); "
        "print(hashlib.sha256(json.dumps(sorted(mimetypes.types_map.items())).encode()).hexdigest())"
    )
    warmed = subprocess.check_output([sys.executable, "-c", warm_code], cwd=REPO_ROOT, text=True).strip()
    assert warmed == baseline
    # In-process idempotent check.
    start_startup_warmups()
    wait_for_mimetypes_warmup()


def _backend_runtime_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module == "backend_runtime":
            found.update(f"backend_runtime.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return {name for name in found if name.startswith("backend_runtime.")}


def test_the_application_imports_only_what_the_frozen_runtime_contains() -> None:
    """PyInstaller freezes the launcher as the entry script. No module can import it by name."""
    frozen: set[str] = set()
    pending = {"backend_runtime.launcher"}
    while pending:
        module = pending.pop()
        reached = _backend_runtime_imports(REPO_ROOT / (module.replace(".", "/") + ".py"))
        pending |= reached - frozen
        frozen |= reached
    assert "backend_runtime.launcher" not in frozen
    used = set().union(*(_backend_runtime_imports(path) for path in (REPO_ROOT / "src").rglob("*.py")))
    assert "backend_runtime.startup_warmups" in used
    assert used <= frozen
