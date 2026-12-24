"""Frozen launcher for the separately staged Scriber application layer."""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import mimetypes
import os
import platform
import shutil
import stat
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from backend_runtime.contract import (
    APPLICATION_DIRECTORY_NAME,
    APPLICATION_ENTRY_POINT,
    APPLICATION_LAYER_SCHEMA_VERSION,
    APPLICATION_MANIFEST_NAME,
    PYTHON_RUNTIME_POLICY_MANIFEST_NAME,
    REQUIRED_PACKAGE_VERSIONS,
    RUNTIME_CONTRACT_NAME,
    RUNTIME_CONTRACT_REVISION,
    RUNTIME_LAYER_SCHEMA_VERSION,
    RUNTIME_MANIFEST_NAME,
    RUNTIME_REQUIRED_IMPORTS,
)
from backend_runtime.runtime_policy import (
    RuntimePolicyError,
    validate_packaged_runtime_policy,
)

BYTECODE_CACHE_DIRECTORY_NAME = "bytecode-cache"
BYTECODE_CACHE_KEY_LENGTH = 24
_APP_HASH_MAX_WORKERS = 4
_APP_HASH_PARALLEL_THRESHOLD = 8
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_WARMUP_LOCK = threading.Lock()
_PLATFORM_WARMUP_STARTED = False
_MIMETYPES_WARMUP_THREAD: threading.Thread | None = None


def start_startup_warmups() -> threading.Thread | None:
    """Overlap slow Windows WMI and registry MIME scans with startup work."""

    global _PLATFORM_WARMUP_STARTED, _MIMETYPES_WARMUP_THREAD
    with _WARMUP_LOCK:
        if not _PLATFORM_WARMUP_STARTED:
            _PLATFORM_WARMUP_STARTED = True
            threading.Thread(
                target=platform.uname,
                name="platform-query",
                daemon=True,
            ).start()
        if _MIMETYPES_WARMUP_THREAD is None and not mimetypes.inited:
            thread = threading.Thread(
                target=mimetypes.init,
                name="mimetypes-init",
                daemon=True,
            )
            thread.start()
            _MIMETYPES_WARMUP_THREAD = thread
        return _MIMETYPES_WARMUP_THREAD


def wait_for_mimetypes_warmup() -> None:
    """Ensure mimetypes.init() finished before aiohttp.web_fileresponse reads it."""

    thread = _MIMETYPES_WARMUP_THREAD
    if thread is not None and thread.is_alive():
        thread.join()


def run_frozen_probe(root: Path) -> int:
    """Lazy wrapper so normal backend startup never imports YouTube probe/yt_dlp."""
    try:
        client_compat = importlib.import_module("src.yt_dlp_client_compat")
    except ModuleNotFoundError as exc:
        if exc.name not in {"src.yt_dlp_client_compat"}:
            raise
    else:
        apply_overrides = getattr(client_compat, "apply_youtube_client_compat_overrides", None)
        if callable(apply_overrides):
            try:
                apply_overrides()
            except ModuleNotFoundError as exc:
                if exc.name != "yt_dlp" and not str(exc.name or "").startswith("yt_dlp."):
                    raise
    from backend_runtime.installer_youtube_holdout_probe import run_frozen_probe as _run_frozen_probe

    return int(_run_frozen_probe(root))


class LayerValidationError(RuntimeError):
    """Raised when installed runtime and application layers do not match."""


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _load_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise LayerValidationError(f"{label} is missing or invalid: {path.name}") from exc
    if not isinstance(value, dict):
        raise LayerValidationError(f"{label} must be a JSON object: {path.name}")
    return value


def _contract(payload: dict[str, Any], label: str) -> dict[str, Any]:
    value = payload.get("runtimeContract")
    if not isinstance(value, dict):
        raise LayerValidationError(f"{label} has no runtime contract.")
    if value.get("name") != RUNTIME_CONTRACT_NAME:
        raise LayerValidationError(f"{label} targets an incompatible runtime.")
    if value.get("revision") != RUNTIME_CONTRACT_REVISION:
        raise LayerValidationError(f"{label} targets an incompatible runtime revision.")
    return value


def validate_runtime_layer(
    runtime_root: Path,
    *,
    executable_path: Path | None = None,
) -> dict[str, Any]:
    """Validate the frozen runtime identity before loading external code."""

    manifest = _load_object(runtime_root / RUNTIME_MANIFEST_NAME, "Runtime manifest")
    if manifest.get("schemaVersion") != RUNTIME_LAYER_SCHEMA_VERSION:
        raise LayerValidationError("Runtime manifest schema is unsupported.")
    if manifest.get("name") != "scriber-backend-runtime-layer":
        raise LayerValidationError("Runtime manifest name is unsupported.")
    _contract(manifest, "Runtime manifest")

    cache_key = manifest.get("cacheKey")
    if not isinstance(cache_key, str) or len(cache_key) != 64:
        raise LayerValidationError("Runtime cache identity is invalid.")
    try:
        int(cache_key, 16)
    except ValueError as exc:
        raise LayerValidationError("Runtime cache identity is invalid.") from exc

    executable = (executable_path or Path(sys.executable)).resolve()
    identity = manifest.get("executable")
    if not isinstance(identity, dict):
        raise LayerValidationError("Runtime executable identity is missing.")
    if identity.get("length") != executable.stat().st_size:
        raise LayerValidationError("Runtime executable length does not match its manifest.")
    if identity.get("sha256") != _sha256(executable):
        raise LayerValidationError("Runtime executable checksum does not match its manifest.")
    content = manifest.get("content")
    if not isinstance(content, dict) or not isinstance(content.get("fileCount"), int):
        raise LayerValidationError("Runtime content identity is missing.")
    files = content.get("files")
    if not isinstance(files, list) or not files or len(files) != content["fileCount"] or len(files) > 32768:
        raise LayerValidationError("Runtime file identity list is missing or invalid.")
    seen_runtime_paths: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise LayerValidationError("Runtime file identity entry is invalid.")
        raw_path = entry.get("path")
        length = entry.get("length")
        checksum = entry.get("sha256")
        if (
            not isinstance(raw_path, str)
            or not raw_path
            or "\\" in raw_path
            or Path(raw_path).is_absolute()
            or any(part in {"", ".", ".."} for part in Path(raw_path).parts)
            or raw_path in seen_runtime_paths
            or not isinstance(length, int)
            or length < 0
            or not isinstance(checksum, str)
            or len(checksum) != 64
        ):
            raise LayerValidationError("Runtime file identity entry is invalid.")
        try:
            int(checksum, 16)
        except ValueError as exc:
            raise LayerValidationError("Runtime file identity entry is invalid.") from exc
        seen_runtime_paths.add(raw_path)
    tree_sha256 = content.get("treeSha256")
    if not isinstance(tree_sha256, str) or len(tree_sha256) != 64:
        raise LayerValidationError("Runtime content identity is invalid.")
    try:
        int(tree_sha256, 16)
    except ValueError as exc:
        raise LayerValidationError("Runtime content identity is invalid.") from exc
    return manifest


def _safe_application_path(app_root: Path, raw_path: object, *, resolved_root: Path | None = None) -> Path:
    if not isinstance(raw_path, str) or not raw_path or "\\" in raw_path:
        raise LayerValidationError("Application manifest contains an invalid path.")
    relative = Path(raw_path)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise LayerValidationError("Application manifest contains an unsafe path.")
    base = resolved_root if resolved_root is not None else app_root.resolve()
    candidate = (base / relative).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise LayerValidationError("Application manifest path escapes its layer.") from exc
    return candidate


def _scan_application_files(resolved_root: Path) -> dict[str, tuple[str, int]]:
    """Collect all regular files under app_root in one scandir pass."""

    actual: dict[str, tuple[str, int]] = {}
    stack: list[tuple[str, str]] = [(os.fspath(resolved_root), "")]
    while stack:
        directory, prefix = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise LayerValidationError(f"Application directory is unreadable: {directory}") from exc
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise LayerValidationError(f"Application entry is unreadable: {entry.name}") from exc
            is_reparse = bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT_ATTR)
            if stat.S_ISLNK(st.st_mode) or is_reparse:
                raise LayerValidationError("Application manifest path escapes its layer.")
            rel = entry.name if not prefix else f"{prefix}/{entry.name}"
            if stat.S_ISDIR(st.st_mode):
                stack.append((entry.path, rel))
            elif stat.S_ISREG(st.st_mode) and rel != APPLICATION_MANIFEST_NAME:
                actual[rel] = (entry.path, st.st_size)
    return actual


def _verify_application_file_hash(item: tuple[str, str, int, str]) -> None:
    raw_path, full_path, expected_length, expected_sha = item
    try:
        with open(full_path, "rb") as handle:
            if os.fstat(handle.fileno()).st_size != expected_length:
                raise LayerValidationError(f"Application file length mismatch: {raw_path}")
            actual_sha = hashlib.file_digest(handle, "sha256").hexdigest()
    except LayerValidationError:
        raise
    except OSError as exc:
        raise LayerValidationError(f"Application file is missing: {raw_path}") from exc
    if actual_sha != expected_sha:
        raise LayerValidationError(f"Application file checksum mismatch: {raw_path}")


def _validate_application_layer_with_digest(
    runtime_root: Path,
    runtime_manifest: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    app_root = runtime_root / APPLICATION_DIRECTORY_NAME
    manifest_path = app_root / APPLICATION_MANIFEST_NAME
    try:
        raw_manifest = manifest_path.read_bytes()
        manifest = json.loads(raw_manifest.decode("utf-8-sig"))
    except Exception as exc:
        raise LayerValidationError(f"Application manifest is missing or invalid: {manifest_path.name}") from exc
    if not isinstance(manifest, dict):
        raise LayerValidationError(f"Application manifest must be a JSON object: {manifest_path.name}")
    if manifest.get("schemaVersion") != APPLICATION_LAYER_SCHEMA_VERSION:
        raise LayerValidationError("Application manifest schema is unsupported.")
    if manifest.get("name") != "scriber-backend-application-layer":
        raise LayerValidationError("Application manifest name is unsupported.")
    if manifest.get("entryPoint") != APPLICATION_ENTRY_POINT:
        raise LayerValidationError("Application entry point is unsupported.")
    _contract(manifest, "Application manifest")
    if manifest.get("runtimeCacheKey") != runtime_manifest.get("cacheKey"):
        raise LayerValidationError("Application and frozen runtime layers do not match.")
    version = manifest.get("applicationVersion")
    if not isinstance(version, str) or not version.strip():
        raise LayerValidationError("Application version is missing.")

    files = manifest.get("files")
    if not isinstance(files, list) or not files or len(files) > 4096:
        raise LayerValidationError("Application file manifest is invalid.")

    resolved_root = app_root.resolve()
    actual = _scan_application_files(resolved_root)
    seen: set[str] = set()
    to_verify: list[tuple[str, str, int, str]] = []
    for entry in files:
        if not isinstance(entry, dict):
            raise LayerValidationError("Application file entry is invalid.")
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path or "\\" in raw_path:
            raise LayerValidationError("Application manifest contains an invalid path.")
        relative = Path(raw_path)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise LayerValidationError("Application manifest contains an unsafe path.")
        if raw_path in seen:
            raise LayerValidationError("Application file manifest contains duplicates.")
        seen.add(raw_path)
        found = actual.get(raw_path)
        if found is None:
            # Confirm via _safe_application_path so symlinks/escapes raise the exact error.
            _safe_application_path(app_root, raw_path, resolved_root=resolved_root)
            raise LayerValidationError(f"Application file is missing: {raw_path}")
        full_path, actual_length = found
        expected_length = entry.get("length")
        if expected_length != actual_length:
            raise LayerValidationError(f"Application file length mismatch: {raw_path}")
        expected_sha = entry.get("sha256")
        if not isinstance(expected_sha, str):
            raise LayerValidationError(f"Application file checksum mismatch: {raw_path}")
        to_verify.append((raw_path, full_path, actual_length, expected_sha))

    if len(actual) != len(seen):
        raise LayerValidationError("Application layer contains unlisted or missing files.")

    if len(to_verify) >= _APP_HASH_PARALLEL_THRESHOLD:
        workers = min(_APP_HASH_MAX_WORKERS, max(1, os.cpu_count() or 1))
        next_index = 0
        index_lock = threading.Lock()
        first_error: list[BaseException] = []

        def _worker() -> None:
            nonlocal next_index
            while True:
                if first_error:
                    return
                with index_lock:
                    if next_index >= len(to_verify):
                        return
                    item = to_verify[next_index]
                    next_index += 1
                try:
                    _verify_application_file_hash(item)
                except BaseException as exc:
                    with index_lock:
                        if not first_error:
                            first_error.append(exc)
                    return

        threads = [threading.Thread(target=_worker, name=f"app-hash-{i}", daemon=True) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if first_error:
            raise first_error[0]
    else:
        for item in to_verify:
            _verify_application_file_hash(item)

    return manifest, hashlib.sha256(raw_manifest).hexdigest()


def validate_application_layer(
    runtime_root: Path,
    runtime_manifest: dict[str, Any],
) -> dict[str, Any]:
    """Validate every first-party application file and runtime binding."""

    manifest, _digest = _validate_application_layer_with_digest(runtime_root, runtime_manifest)
    return manifest


def check_imports(
    imports: Iterable[tuple[str, str]] = RUNTIME_REQUIRED_IMPORTS,
    import_module: Callable[[str], object] = importlib.import_module,
) -> list[dict[str, str]]:
    missing: list[dict[str, str]] = []
    for module_name, reason in imports:
        try:
            import_module(module_name)
        except Exception as exc:
            missing.append(
                {
                    "module": module_name,
                    "reason": reason,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    return missing


def check_package_versions(
    requirements: Iterable[tuple[str, str]] = REQUIRED_PACKAGE_VERSIONS,
    version_for: Callable[[str], str] = importlib.metadata.version,
) -> list[dict[str, str]]:
    mismatches: list[dict[str, str]] = []
    for package_name, expected_version in requirements:
        try:
            installed_version = version_for(package_name)
        except Exception as exc:
            mismatches.append(
                {
                    "module": f"distribution:{package_name}",
                    "reason": f"required package version {expected_version}",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        if installed_version != expected_version:
            mismatches.append(
                {
                    "module": f"distribution:{package_name}",
                    "reason": f"required package version {expected_version}",
                    "error": f"VersionMismatch: installed {installed_version}",
                }
            )
    return mismatches


def run_runtime_layer_check() -> int:
    missing = [*check_imports(), *check_package_versions()]
    print(json.dumps({"ok": not missing, "missing": missing}, separators=(",", ":")))
    return 1 if missing else 0


def _runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _validate_python_runtime(root: Path, runtime_manifest: dict[str, Any]) -> None:
    policy_path = root / PYTHON_RUNTIME_POLICY_MANIFEST_NAME
    content = runtime_manifest.get("content")
    files = content.get("files") if isinstance(content, dict) else None
    entries = (
        [
            entry
            for entry in files
            if isinstance(entry, dict) and entry.get("path") == PYTHON_RUNTIME_POLICY_MANIFEST_NAME
        ]
        if isinstance(files, list)
        else []
    )
    if (
        len(entries) != 1
        or not policy_path.is_file()
        or entries[0].get("length") != policy_path.stat().st_size
        or entries[0].get("sha256") != _sha256(policy_path)
    ):
        raise LayerValidationError("Python runtime policy does not match the frozen runtime layer.")
    try:
        validate_packaged_runtime_policy(
            root,
            require_supervisor_environment=(os.getenv("SCRIBER_RUNTIME_MODE") == "tauri-supervised"),
        )
    except RuntimePolicyError as exc:
        raise LayerValidationError(str(exc)) from exc


def _bytecode_cache_root() -> Path | None:
    """Return the user-data cache directory without creating the data directory."""

    raw = os.getenv("SCRIBER_DATA_DIR", "").strip()
    if raw:
        data_dir = Path(raw).expanduser()
    elif getattr(sys, "frozen", False) and os.getenv("LOCALAPPDATA"):
        data_dir = Path(os.environ["LOCALAPPDATA"]) / "Scriber"
    else:
        return None
    # A missing data directory means first run. The application owns its creation
    # and legacy migration, so that single start compiles without caching.
    if not data_dir.is_absolute() or not data_dir.is_dir():
        return None
    return data_dir / BYTECODE_CACHE_DIRECTORY_NAME


def _enable_bytecode_cache(app_root: Path, *, manifest_sha256: str | None = None) -> Path | None:
    """Keep compiled application modules between starts, outside the app layer.

    The directory name is bound to the validated application manifest, so an
    update, downgrade or changed file can never load bytecode of another build.
    Python falls back to compiling the source when the cache cannot be used.
    """

    try:
        cache_root = _bytecode_cache_root()
        if cache_root is None:
            return None
        digest = manifest_sha256 or _sha256(app_root / APPLICATION_MANIFEST_NAME)
        key = digest[:BYTECODE_CACHE_KEY_LENGTH]
        current = cache_root / key
        current.mkdir(parents=True, exist_ok=True)
        for sibling in cache_root.iterdir():
            if (
                sibling.name != key
                and len(sibling.name) == BYTECODE_CACHE_KEY_LENGTH
                and set(sibling.name) <= set("0123456789abcdef")
                and sibling.is_dir()
                and not sibling.is_symlink()
                and not sibling.is_junction()
            ):
                shutil.rmtree(sibling, ignore_errors=True)
    except OSError:
        return None
    sys.pycache_prefix = os.fspath(current)
    sys.dont_write_bytecode = False
    return current


def _activate_application_layer(
    root: Path,
    runtime_manifest: dict[str, Any],
) -> dict[str, Any]:
    # The application layer is an exact, checksummed file set.  Never let a
    # physical source import add unlisted ``__pycache__`` files beside it.
    # Bytecode is only written after it has been redirected to the user cache.
    sys.dont_write_bytecode = True
    app_manifest, manifest_sha256 = _validate_application_layer_with_digest(root, runtime_manifest)
    app_root = root / APPLICATION_DIRECTORY_NAME
    _enable_bytecode_cache(app_root, manifest_sha256=manifest_sha256)
    app_root_text = os.fspath(app_root)
    if app_root_text not in sys.path:
        sys.path.insert(0, app_root_text)

    version_module = importlib.import_module("src.version")
    if getattr(version_module, "__version__", None) != app_manifest["applicationVersion"]:
        raise LayerValidationError("Application code version does not match its manifest.")
    return app_manifest


def launch_application(runtime_root: Path | None = None) -> int:
    start_startup_warmups()
    root = (runtime_root or _runtime_root()).resolve()
    runtime_manifest = validate_runtime_layer(root)
    if getattr(sys, "frozen", False) or (root / PYTHON_RUNTIME_POLICY_MANIFEST_NAME).is_file():
        _validate_python_runtime(root, runtime_manifest)
    _activate_application_layer(root, runtime_manifest)
    worker = importlib.import_module("src.backend_worker")
    main = getattr(worker, "main", None)
    if not callable(main):
        raise LayerValidationError("Application entry point is not callable.")
    return int(main())


def main() -> int:
    if "--runtime-layer-check" in sys.argv:
        return run_runtime_layer_check()
    try:
        if "--installer-youtube-holdout-probe" in sys.argv:
            if sys.argv != [sys.argv[0], "--installer-youtube-holdout-probe"]:
                raise LayerValidationError("Installer YouTube holdout probe accepts no command-line payload.")
            root = _runtime_root().resolve()
            runtime_manifest = validate_runtime_layer(root)
            _validate_python_runtime(root, runtime_manifest)
            _activate_application_layer(root, runtime_manifest)
            return run_frozen_probe(root)
        return launch_application()
    except LayerValidationError as exc:
        print(
            json.dumps(
                {"ok": False, "error": "backend_layer_validation_failed", "message": str(exc)},
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
