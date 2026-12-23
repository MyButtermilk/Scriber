"""
Local ONNX-based Speech-to-Text using onnx-asr library.
Supports automatic model download from Hugging Face.

Supported Models:
- nemo-canary-1b-v2: NVIDIA Canary 1B v2 (multilingual: en, de, fr, es)
- nemo-parakeet-tdt-0.6b-v3: NVIDIA Parakeet TDT v3 (25 European languages)
- parakeet-primeline: Primeline German Parakeet ONNX export
"""

import asyncio
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import wave
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from loguru import logger

from src import cohere_model as cohere
from src.onnx_catalog import DEFAULT_MODEL, ONNX_MODELS, ModelBusyError, model_metadata
from src.runtime.ffmpeg_commands import classify_ffmpeg_stderr, wav_pcm_transcode_args
from src.runtime.media_tools import require_media_tool
from src.runtime.onnx_import import load_onnxruntime
from src.runtime.subprocess_utils import communicate_or_kill_on_cancel, hidden_subprocess_kwargs

# Lazy imports to avoid startup delay if onnx-asr not installed
_onnx_asr = None
_model_cache: dict[str, Any] = {}
_model_load_lock = threading.Lock()
_download_lock = threading.Lock()
_download_state_lock = threading.Lock()
_download_state: dict[tuple[str, str], dict[str, Any]] = {}
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="onnx_stt")
_model_use_lock = threading.Lock()
_model_users: Counter[str] = Counter()
_release_on_idle: set[str] = set()
_removing_models: set[str] = set()


def get_model_cache_dir() -> Path:
    """Get or create the model cache directory."""
    cache_env = os.getenv("SCRIBER_MODEL_CACHE", "")
    if cache_env:
        cache_dir = Path(cache_env).expanduser()
        # Ensure huggingface_hub uses the same cache location
        os.environ["HF_HUB_CACHE"] = str(cache_dir)
    else:
        hf_hub_cache = os.getenv("HF_HUB_CACHE", "")
        if hf_hub_cache:
            cache_dir = Path(hf_hub_cache).expanduser()
        else:
            hf_home = os.getenv("HF_HOME", "")
            if hf_home:
                cache_dir = Path(hf_home).expanduser() / "hub"
            else:
                cache_dir = Path.home() / ".cache" / "huggingface" / "hub"

    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _get_onnx_asr():
    """Lazy import onnx_asr to avoid startup delay."""
    global _onnx_asr
    if _onnx_asr is None:
        try:
            load_onnxruntime()
            import onnx_asr

            _onnx_asr = onnx_asr
            logger.debug("onnx-asr library loaded successfully")
        except ImportError as e:
            logger.error(f"onnx-asr not installed: {e}")
            raise ImportError("onnx-asr library not installed. Install with: pip install onnx-asr[cpu,hub]") from e
    return _onnx_asr


def is_onnx_available() -> bool:
    """Check whether this build contains local ASR, without loading its runtime.

    Pages ask this for users who never select the provider. Loading takes up to
    two seconds.
    """
    if _onnx_asr is not None:
        return True
    try:
        return all(importlib.util.find_spec(name) is not None for name in ("onnx_asr", "onnxruntime"))
    except ImportError, ValueError:
        return False


def _nonempty_file(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _directory_has_files(path: Path, filenames: list[str]) -> bool:
    return all(_nonempty_file(path / name) for name in filenames) if filenames else path.is_dir()


def _uses_archive(model_name: str, quantization_label: str) -> bool:
    info = ONNX_MODELS.get(model_name, {})
    if not info.get("load_from_archive"):
        return False
    quantizations = info.get("archive_quantizations")
    return not quantizations or quantization_label in quantizations


def _uses_snapshot_path(model_name: str, quantization_label: str) -> bool:
    info = ONNX_MODELS.get(model_name, {})
    return bool(info.get("load_from_snapshot")) or quantization_label in (
        info.get("load_from_snapshot_quantizations") or ()
    )


def _archive_required_files(model_name: str, quantization_label: str) -> list[str]:
    info = ONNX_MODELS.get(model_name, {})
    return [*info.get("archive_model_files", ()), *info.get("archive_common_files", ())]


def _archive_extract_dir(model_name: str, quantization_label: str) -> Path:
    info = ONNX_MODELS.get(model_name, {})
    version = str(info.get("archive_version") or "model")
    return get_model_cache_dir() / "scriber-extracted" / f"{model_name}-{version}-{quantization_label}"


def _archive_is_extracted(model_name: str, quantization_label: str) -> bool:
    return _directory_has_files(
        _archive_extract_dir(model_name, quantization_label),
        _archive_required_files(model_name, quantization_label),
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_archive_payload_root(root: Path, required_files: list[str]) -> Path:
    if _directory_has_files(root, required_files):
        return root
    for child in root.iterdir():
        if child.is_dir() and _directory_has_files(child, required_files):
            return child
    raise FileNotFoundError(f"Extracted archive is missing required files: {required_files}")


def _safe_extract_zip(archive: zipfile.ZipFile, destination: Path) -> None:
    destination_root = destination.resolve()
    for member in archive.infolist():
        target = (destination / member.filename).resolve()
        if destination_root != target and destination_root not in target.parents:
            raise ValueError(f"Refusing to extract unsafe archive member: {member.filename}")
    archive.extractall(destination)


def _set_download_state(
    model_name: str,
    status: str,
    progress: float | None = None,
    message: str = "",
    *,
    quantization: str | None = None,
) -> None:
    _, quantization_label = _normalize_quantization(quantization, model_name)
    with _download_state_lock:
        _download_state[(model_name, quantization_label)] = {
            "status": status,
            "progress": progress,
            "message": message,
            "quantization": quantization_label,
        }


def _notify_download_progress(
    on_progress: Callable[[float, str], None] | None,
    progress: float,
    message: str,
) -> None:
    if not on_progress:
        return
    try:
        on_progress(progress, message)
    except Exception as exc:
        logger.debug(f"ONNX download progress callback failed: {exc}")


def _notify_transcription_progress(
    on_progress: Callable[[str], None] | None,
    message: str,
) -> None:
    if not on_progress:
        return
    try:
        on_progress(message)
    except Exception as exc:
        logger.debug("ONNX transcription progress callback failed: {}", type(exc).__name__)


def _normalize_quantization(quantization: str | None, model_name: str) -> tuple[str | None, str]:
    """Return (runtime format, label) where fp32 maps to None for onnx-asr."""
    q = str(quantization or cohere.default_quantization(model_name)).strip().lower()
    if q in ("fp32", "float32", "full"):
        return None, "fp32"
    return q, q


def _get_supported_quantizations(model_name: str) -> list[str]:
    info = ONNX_MODELS.get(model_name, {})
    return list(info.get("supported_quantizations") or ["int8", "fp32"])


def _candidate_cache_dirs() -> list[Path | None]:
    """Return possible HF cache dirs (including default None)."""
    candidates: list[Path] = []
    try:
        candidates.append(get_model_cache_dir())
    except Exception as exc:
        logger.debug("ONNX model-cache directory lookup failed: {}", type(exc).__name__)
    env_cache = os.getenv("HF_HUB_CACHE", "")
    if env_cache:
        candidates.append(Path(env_cache).expanduser())
    env_home = os.getenv("HF_HOME", "")
    if env_home:
        candidates.append(Path(env_home).expanduser() / "hub")
    candidates.append(Path.home() / ".cache" / "huggingface" / "hub")

    # Keep preference order and let the Hub resolve its own default last.
    return [path for path in dict.fromkeys(candidates) if path.exists()] + [None]


def _resolve_repo_id(model_name: str, quantization_label: str) -> str | None:
    info = ONNX_MODELS.get(model_name, {})
    repo_map = info.get("hf_repo_by_quantization") or {}
    return repo_map.get(quantization_label, info.get("hf_repo"))


def _build_allow_patterns(model_name: str, quantization_label: str) -> list[str]:
    """Build allow_patterns for snapshot_download based on model + quantization."""
    if model_name == cohere.MODEL_ID:
        return list(cohere.FILES)
    info = ONNX_MODELS.get(model_name, {})
    if _uses_archive(model_name, quantization_label):
        return [info[key] for key in ("archive", "manifest", "sha256_file") if info.get(key)]

    if quantization_label in (info.get("download_full_snapshot_quantizations") or []):
        return []

    patterns = ["config.json", "vocab.txt"]
    if model_name == "nemo-canary-1b-v2":
        decoder = "decoder-model"
    elif model_name in {"nemo-parakeet-tdt-0.6b-v3", "parakeet-primeline"}:
        decoder = "decoder_joint-model"
    else:
        return patterns if quantization_label == "fp32" else []

    suffix = "" if quantization_label == "fp32" else f"*{quantization_label}*"
    patterns.extend(f"{name}{suffix}.onnx" for name in ("encoder-model", decoder))
    if quantization_label == "fp32" and model_name != "parakeet-primeline":
        patterns.append("encoder-model.onnx.data")
    return patterns


def _cached_snapshot(repo_id: str, allow_patterns: list[str]) -> Path | None:
    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import LocalEntryNotFoundError

    for cache_dir in _candidate_cache_dirs():
        try:
            path = Path(
                snapshot_download(
                    repo_id=repo_id, cache_dir=cache_dir, local_files_only=True, allow_patterns=allow_patterns or None
                )
            )
        except LocalEntryNotFoundError:
            continue
        if _snapshot_has_required_files(path, allow_patterns):
            return path
    return None


def _snapshot_model_path(model_name: str, quantization_label: str) -> Path:
    """Ensure a model snapshot exists and return its local path."""
    from huggingface_hub import snapshot_download

    repo_id = _resolve_repo_id(model_name, quantization_label)
    if not repo_id:
        raise ValueError(f"Missing repo for model: {model_name}")
    allow_patterns = _build_allow_patterns(model_name, quantization_label)
    cached = _cached_snapshot(repo_id, allow_patterns)
    if cached is not None:
        return cached
    snapshot_path = Path(
        snapshot_download(
            repo_id=repo_id,
            cache_dir=get_model_cache_dir(),
            allow_patterns=allow_patterns or None,
        )
    )
    if allow_patterns and not _snapshot_has_required_files(snapshot_path, allow_patterns):
        raise FileNotFoundError(f"Downloaded snapshot is incomplete for {model_name} ({quantization_label})")
    return snapshot_path


def _snapshot_has_required_files(snapshot_path: Path, allow_patterns: list[str]) -> bool:
    # Exact paths need one stat each. Walk only for wildcard names, and
    # stop once the last required file has been found.
    missing = set()
    for pattern in allow_patterns:
        if any(c in pattern for c in "*?["):
            missing.add(pattern)
        elif not _nonempty_file(snapshot_path / pattern):
            return False
    if not missing:
        return bool(allow_patterns) or snapshot_path.is_dir()
    for path in snapshot_path.rglob("*"):
        relative = path.relative_to(snapshot_path).as_posix()
        matches = {pattern for pattern in missing if fnmatch(relative, pattern)}
        if matches and _nonempty_file(path):
            missing.difference_update(matches)
            if not missing:
                return True
    return False


def _archive_model_path(
    model_name: str,
    quantization_label: str,
    *,
    local_files_only: bool = False,
) -> Path:
    """Return the extracted DeskScribe ONNX package directory for archive models."""
    from huggingface_hub import hf_hub_download

    info = ONNX_MODELS.get(model_name, {})
    archive_name = str(info.get("archive") or "")
    if not archive_name:
        raise ValueError(f"Model {model_name} is configured as archive-backed but has no archive file")

    required = _archive_required_files(model_name, quantization_label)
    extract_dir = _archive_extract_dir(model_name, quantization_label)
    if _directory_has_files(extract_dir, required):
        return extract_dir

    repo_id = _resolve_repo_id(model_name, quantization_label)
    if not repo_id:
        raise ValueError(f"Missing repo for model: {model_name}")

    manifest_name = str(info.get("manifest") or "")
    sha256_name = str(info.get("sha256_file") or "")
    if not manifest_name or not sha256_name:
        raise ValueError(f"Archive metadata is incomplete for model: {model_name}")

    cache_dir = get_model_cache_dir()

    def fetch(filename: str) -> Path:
        return Path(
            hf_hub_download(repo_id=repo_id, filename=filename, cache_dir=cache_dir, local_files_only=local_files_only)
        )

    archive_path = fetch(archive_name)
    manifest_path = fetch(manifest_name)
    sha256_path = fetch(sha256_name)

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid archive manifest {manifest_name}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"Invalid archive manifest {manifest_name}: expected a JSON object")
    if str(manifest.get("archive") or "") != archive_name:
        raise ValueError(f"Archive manifest does not describe {archive_name}")
    manifest_required_values = manifest.get("required_files")
    if not isinstance(manifest_required_values, list):
        raise ValueError(f"Invalid archive manifest {manifest_name}: required_files must be a list")
    manifest_required = {
        str(filename) for filename in manifest_required_values if isinstance(filename, str) and filename
    }
    missing_manifest_files = sorted(set(required) - manifest_required)
    if missing_manifest_files:
        raise ValueError(f"Archive manifest is missing required files: {missing_manifest_files}")

    sidecar_tokens = sha256_path.read_text(encoding="utf-8").strip().split()
    sidecar_sha = sidecar_tokens[0].lower() if sidecar_tokens else ""
    try:
        valid_sidecar_sha = len(sidecar_sha) == 64 and int(sidecar_sha, 16) >= 0
    except ValueError:
        valid_sidecar_sha = False
    if not valid_sidecar_sha:
        raise ValueError(f"Invalid SHA-256 sidecar: {sha256_name}")
    if len(sidecar_tokens) > 1 and Path(sidecar_tokens[-1]).name != archive_name:
        raise ValueError(f"SHA-256 sidecar does not describe {archive_name}")

    expected_sha = str(info.get("sha256") or "").strip().lower()
    manifest_sha = str(manifest.get("sha256") or "").strip().lower()
    expected_hashes = {value for value in (expected_sha, manifest_sha, sidecar_sha) if value}
    if len(expected_hashes) != 1:
        raise ValueError(f"Conflicting SHA-256 metadata for {archive_name}: {sorted(expected_hashes)}")
    verified_sha = next(iter(expected_hashes))
    actual_sha = _sha256_file(archive_path)
    if actual_sha.lower() != verified_sha:
        raise ValueError(f"Checksum mismatch for {archive_name}: expected {verified_sha}, got {actual_sha}")
    manifest_size = manifest.get("size")
    if isinstance(manifest_size, int) and manifest_size > 0:
        actual_size = archive_path.stat().st_size
        if actual_size != manifest_size:
            raise ValueError(f"Size mismatch for {archive_name}: expected {manifest_size}, got {actual_size}")

    tmp_dir = extract_dir.with_name(f"{extract_dir.name}.tmp-{os.getpid()}")
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(archive_path) as archive:
            _safe_extract_zip(archive, tmp_dir)

        payload_root = _find_archive_payload_root(tmp_dir, required)
        shutil.rmtree(extract_dir, ignore_errors=True)
        extract_dir.parent.mkdir(parents=True, exist_ok=True)
        if payload_root == tmp_dir:
            shutil.move(str(tmp_dir), str(extract_dir))
        else:
            shutil.move(str(payload_root), str(extract_dir))
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    if not _directory_has_files(extract_dir, required):
        raise FileNotFoundError(f"Extracted model is missing required files: {required}")
    logger.info(f"Archive-backed ONNX model prepared at: {extract_dir}")
    return extract_dir


def _format_bytes(value: int) -> str:
    if value < 1024:
        return f"{value} B"
    if value < 1024**2:
        return f"{value / 1024:.1f} KB"
    if value < 1024**3:
        return f"{value / (1024**2):.1f} MB"
    return f"{value / (1024**3):.1f} GB"


def _list_repo_files(repo_id: str, allow_patterns: list[str]) -> list[dict[str, Any]]:
    """Return repo files with sizes filtered by allow_patterns."""
    try:
        from huggingface_hub import HfApi
    except Exception as exc:
        logger.warning(f"HuggingFace Hub not available: {exc}")
        return []

    try:
        info = HfApi().model_info(repo_id, files_metadata=True)
    except Exception as exc:
        logger.warning(f"Failed to fetch repo metadata for {repo_id}: {exc}")
        return []

    files: list[dict[str, Any]] = []
    for sibling in info.siblings or []:
        filename = sibling.rfilename
        if allow_patterns and not any(fnmatch(filename, pattern) for pattern in allow_patterns):
            continue
        size = getattr(sibling, "size", None)
        if size is None and getattr(sibling, "lfs", None):
            size = getattr(sibling.lfs, "size", None)
        files.append({"filename": filename, "size": int(size or 0)})
    return files


def get_download_state(
    model_name: str,
    quantization: str | None = None,
) -> dict[str, Any]:
    with _download_state_lock:
        if quantization is not None:
            _, quantization_label = _normalize_quantization(quantization, model_name)
            return dict(_download_state.get((model_name, quantization_label), {}))
        matching = [state for (candidate, _label), state in _download_state.items() if candidate == model_name]
        if not matching:
            return {}
        active = next((state for state in matching if state.get("status") == "downloading"), None)
        return dict(active or matching[-1])


def is_model_downloading(model_name: str, quantization: str | None = None) -> bool:
    return get_download_state(model_name, quantization).get("status") == "downloading"


def get_model_status(model_name: str, quantization: str | None = None) -> dict[str, Any]:
    """Get download status + availability for a model."""
    state = get_download_state(model_name, quantization)
    status = state.get("status")
    progress = state.get("progress")
    message = state.get("message", "")

    if status in ("downloading", "error"):
        default = 0.0 if status == "downloading" else -1.0
        return {
            "downloaded": False,
            "status": status,
            "progress": default if progress is None else progress,
            "message": message,
        }

    downloaded = is_model_downloaded(model_name, quantization=quantization)
    return {
        "downloaded": downloaded,
        "status": "ready" if downloaded else "not_downloaded",
        "progress": 100.0 if downloaded else 0.0,
        "message": "Ready" if downloaded else "Not downloaded",
    }


def is_model_downloaded(model_name: str, quantization: str | None = None) -> bool:
    """
    Check if a model is already downloaded in the HuggingFace cache.
    """
    if model_name not in ONNX_MODELS:
        return False

    try:
        _, q_label = _normalize_quantization(quantization, model_name)
        supported = _get_supported_quantizations(model_name)
        if q_label not in supported:
            return False

        if model_name == cohere.MODEL_ID:
            return cohere.installed(cohere.directory(get_model_cache_dir()))
        if _uses_archive(model_name, q_label):
            return _archive_is_extracted(model_name, q_label)

        repo_id = _resolve_repo_id(model_name, q_label)
        return bool(repo_id and _cached_snapshot(repo_id, _build_allow_patterns(model_name, q_label)))
    except Exception as e:
        logger.debug(f"Could not check model cache status: {e}")
        return False


def get_model_info(model_name: str) -> dict | None:
    """Get metadata for a model."""
    return ONNX_MODELS.get(model_name)


def model_details(model_id: str, quantization: str | None = None) -> dict[str, Any] | None:
    if model_id not in ONNX_MODELS:
        return None
    return {**model_metadata(model_id), **get_model_status(model_id, quantization=quantization)}


def list_available_models(quantization: str | None = None) -> list[dict]:
    return [
        {**details, "supportsTimestamps": info["supports_timestamps"]}
        for model_id, info in ONNX_MODELS.items()
        if (details := model_details(model_id, cohere.default_quantization(model_id, quantization))) is not None
    ]


def _download_model_files(
    repo_id: str,
    cache_dir: Path,
    allow_patterns: list[str],
    progress: Callable[[float, str], None],
) -> None:
    """Report one transfer's progress without replacing the Hub's global progress classes."""
    from huggingface_hub import hf_hub_download, snapshot_download
    from huggingface_hub.utils import LocalEntryNotFoundError
    from huggingface_hub.utils.tqdm import tqdm

    managed = cohere.directory(cache_dir) if repo_id == cohere.REPO else None
    if managed is None:
        files = _list_repo_files(repo_id, allow_patterns)
    else:
        progress(0.0, "Checking local files...")
        files = [{"filename": name, "size": size} for name, (size, _) in cohere.FILES.items()]
    if not files:
        # Metadata can be unavailable even when the Hub can resolve a snapshot.
        class FileCountProgress(tqdm):
            def __init__(self, *args, **kwargs):
                self.count_files = kwargs.get("unit") != "B"
                kwargs["disable"] = True
                super().__init__(*args, **kwargs)

            def update(self, n=1):
                if self.count_files and self.total:
                    with self.get_lock():
                        self.n += n or 0
                        progress(min(99.9, 100 * self.n / self.total), f"Downloading files {self.n}/{self.total}...")

            def __iter__(self):
                # Older thread maps wrap an iterable, newer ones call update on completion.
                for item in super().__iter__():
                    self.update()
                    yield item

        local = Path(
            snapshot_download(
                repo_id=repo_id,
                cache_dir=cache_dir,
                allow_patterns=allow_patterns or None,
                tqdm_class=FileCountProgress,
            )
        )
        if not _snapshot_has_required_files(local, allow_patterns):
            raise FileNotFoundError("Downloaded snapshot is incomplete")
        return

    total = sum(item["size"] for item in files)
    completed = 0
    last_emit = 0.0

    def report_bytes(current: int, *, force: bool = False) -> None:
        nonlocal last_emit
        now = time.monotonic()
        if not total or (not force and now - last_emit < 0.25):
            return
        last_emit = now
        progress(
            min(99.9, 100 * current / total),
            f"Downloading {filename} ({_format_bytes(current)}/{_format_bytes(total)})",
        )

    class ByteProgress(tqdm):
        def __init__(self, *args, **kwargs):
            kwargs["disable"] = True
            super().__init__(*args, **kwargs)

        def update(self, n=1):
            self.n += n or 0
            report_bytes(completed + int(self.n))

    for count, item in enumerate(files, start=1):
        filename = item["filename"]
        if managed is not None:
            local = managed / filename
            if not cohere.matches(managed, filename):
                hf_hub_download(
                    repo_id=repo_id,
                    filename=filename,
                    revision=cohere.REVISION,
                    local_dir=managed,
                    token=False,
                    force_download=local.exists(),
                    tqdm_class=ByteProgress,
                )
        else:
            try:
                local = Path(
                    hf_hub_download(repo_id=repo_id, filename=filename, cache_dir=cache_dir, local_files_only=True)
                )
            except LocalEntryNotFoundError:
                local = Path(
                    hf_hub_download(repo_id=repo_id, filename=filename, cache_dir=cache_dir, tqdm_class=ByteProgress)
                )
        if not _nonempty_file(local):
            raise FileNotFoundError(f"Missing file in downloaded model: {filename}")
        completed += item["size"]
        if total:
            report_bytes(completed, force=True)
        else:
            progress(min(99.9, 100 * count / len(files)), f"Downloading files {count}/{len(files)}...")
    if managed is not None:
        progress(99.9, "Verifying model files...")
        cohere.verify(managed, publish=True)


async def download_model(
    model_name: str,
    quantization: str | None = None,
    on_progress: Callable[[float, str], None] | None = None,
) -> bool:
    """
    Download model from Hugging Face with progress callback.

    Args:
        model_name: Name of the model (e.g., "nemo-canary-1b-v2")
        on_progress: Callback(progress_percent, status_message)

    Returns:
        True on success, False on failure.
    """
    if model_name not in ONNX_MODELS:
        logger.error(f"Unknown model: {model_name}")
        return False

    _quantization_onnx, q_label = _normalize_quantization(quantization, model_name)
    supported = _get_supported_quantizations(model_name)
    if q_label not in supported:
        _set_download_state(
            model_name,
            "error",
            -1.0,
            f"Quantization not supported: {q_label}",
            quantization=q_label,
        )
        raise ValueError(f"Quantization not supported: {q_label}")

    def already_downloaded() -> bool:
        if not is_model_downloaded(model_name, quantization=q_label):
            return False
        _set_download_state(model_name, "ready", 100.0, "Already downloaded", quantization=q_label)
        _notify_download_progress(on_progress, 100.0, "Already downloaded")
        return True

    loop = asyncio.get_running_loop()
    if await loop.run_in_executor(_executor, already_downloaded):
        return True

    repo_id = _resolve_repo_id(model_name, q_label)
    if not repo_id:
        _set_download_state(model_name, "error", -1.0, "Missing repo for model", quantization=q_label)
        return False
    allow_patterns = _build_allow_patterns(model_name, q_label)
    start_msg = f"Downloading model files ({q_label}). This can take a while..."
    with _download_state_lock:
        if any(
            candidate == model_name and state.get("status") == "downloading"
            for (candidate, _label), state in _download_state.items()
        ):
            logger.info(f"Download already in progress for {model_name}")
            return False
        _download_state[(model_name, q_label)] = {
            "status": "downloading",
            "progress": 0.0,
            "message": start_msg,
            "quantization": q_label,
        }
    _notify_download_progress(on_progress, 0.0, start_msg)

    def progress(percent: float, message: str) -> None:
        _set_download_state(model_name, "downloading", percent, message, quantization=q_label)
        _notify_download_progress(on_progress, percent, message)

    def _download():
        with _download_lock:
            try:
                # A second request may have passed the optimistic checks while
                # another worker owned the lock. Re-check after serialization.
                if already_downloaded():
                    return True
                cache_dir = get_model_cache_dir()
                logger.info("Downloading ONNX model: {} from {}", model_name, repo_id)
                _download_model_files(repo_id, cache_dir, allow_patterns, progress)
                if _uses_archive(model_name, q_label):
                    progress(99.9, "Preparing local model package...")
                    _archive_model_path(model_name, q_label, local_files_only=True)

                _set_download_state(model_name, "ready", 100.0, "Download complete", quantization=q_label)
                _notify_download_progress(on_progress, 100.0, "Download complete!")

                logger.info("Model downloaded: {}", model_name)
                return True

            except Exception as exc:
                logger.error("Model download failed for {} (error_type={})", model_name, type(exc).__name__)
                message = str(exc)
                if model_name == cohere.MODEL_ID and message != cohere.VERIFICATION_ERROR:
                    message = cohere.DOWNLOAD_ERROR
                _set_download_state(model_name, "error", -1.0, message, quantization=q_label)
                _notify_download_progress(
                    on_progress, -1.0, message if model_name == cohere.MODEL_ID else f"Download failed: {message}"
                )
                return False

    # Run download in thread pool to not block event loop
    try:
        worker = loop.run_in_executor(_executor, _download)
    except Exception as exc:
        _set_download_state(model_name, "error", -1.0, str(exc), quantization=q_label)
        raise
    return await asyncio.shield(worker)


@dataclass(slots=True)
class ModelSession:
    _eviction: Future[bool] | None = None

    async def wait_for_eviction(self) -> None:
        """Only wait for work scheduled by this session's own last release."""
        if self._eviction is not None:
            await asyncio.shield(asyncio.wrap_future(self._eviction))


@contextlib.contextmanager
def model_session(model_name: str, *, removing: bool = False) -> Iterator[ModelSession]:
    """Protect buffered speech until the last pipeline finishes its final flush.

    Change ownership under a short lock. Never block capture on disk I/O or
    prevent two local jobs from sharing the same model.
    """
    session = ModelSession()
    with _model_use_lock:
        if model_name in _removing_models or (removing and _model_users[model_name]):
            raise ModelBusyError("The local speech model is in use or being removed.")
        if removing:
            _removing_models.add(model_name)
        else:
            _model_users[model_name] += 1
    try:
        yield session
    finally:
        release = False
        with _model_use_lock:
            if removing:
                _removing_models.remove(model_name)
            else:
                _model_users[model_name] -= 1
                if not _model_users[model_name]:
                    del _model_users[model_name]
                    release = model_name in _release_on_idle
        if release:
            session._eviction = _schedule_eviction(model_name)


def _schedule_eviction(model_name: str) -> Future[bool] | None:
    try:
        return _executor.submit(_evict_if_idle, model_name)
    except RuntimeError:  # executor shutdown
        return None


def _evict_if_idle(model_name: str) -> bool:
    # Construct and destroy native sessions on a worker. A new job can have
    # arrived while this eviction was waiting behind a preload.
    with _model_load_lock, _model_use_lock:
        if _model_users[model_name] or model_name not in _release_on_idle:
            return False
        _release_on_idle.remove(model_name)
        keys = [key for key in _model_cache if key.startswith(f"{model_name}_")]
        removed = [_model_cache.pop(key) for key in keys]
    # Drop references after releasing both locks.
    return bool(removed)


def keep_model_warm(model_name: str) -> None:
    """Keep the reselected model as the single warm session after jobs finish."""
    with _model_use_lock:
        _release_on_idle.discard(model_name)
        cached = {key.rsplit("_", 2)[0] for key in tuple(_model_cache)}
    if model_name in cached:
        for other in cached - {model_name}:
            release_idle_model(other)


def release_idle_model(model_name: str) -> None:
    """Free an unused model without delaying an active file job or audio capture."""
    with _model_use_lock:
        # Browsing the catalog alone must not create an executor thread.
        if not _model_users[model_name] and not _model_cache and not _model_load_lock.locked():
            return
        _release_on_idle.add(model_name)
        if _model_users[model_name]:
            return
    _schedule_eviction(model_name)


def load_model(
    model_name: str = DEFAULT_MODEL,
    quantization: str | None = None,
    use_vad: bool = True,
):
    """Load one model instance at a time to avoid duplicate multi-GB sessions."""
    with _model_load_lock:
        return _load_model_impl(model_name, quantization, use_vad)


def _session_key(model_name: str, quantization_label: str, use_vad: bool) -> str:
    if model_name == cohere.MODEL_ID:
        # The decoder already handles long audio. Reuse it for both live PCM and files.
        use_vad = False
    return f"{model_name}_{quantization_label}_{use_vad}"


def _preload_downloaded_model(model_name: str, quantization: str | None, use_vad: bool) -> bool:
    _, label = _normalize_quantization(quantization, model_name)
    with _model_load_lock:
        if _session_key(model_name, label, use_vad) in _model_cache:
            return True
    # A preload must never start a multi-GB download behind the user's back.
    if not is_model_downloaded(model_name, quantization):
        return False
    load_model(model_name, quantization, use_vad)
    return True


def _log_model_preload_result(future: asyncio.Future) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        logger.warning("ONNX model preload failed (error_type={})", type(exc).__name__)


def _submit_model_work(model_name: str, operation: Callable[..., Any], *args: Any) -> asyncio.Future:
    # Reserve before queueing. Only the executor knows when a cancelled
    # waiter's worker has actually stopped using the model and its files.
    loop = asyncio.get_running_loop()
    with contextlib.ExitStack() as stack:
        stack.enter_context(model_session(model_name))
        worker = _executor.submit(operation, *args)
        lease = stack.pop_all()
    worker.add_done_callback(lambda _: lease.close())
    return asyncio.wrap_future(worker, loop=loop)


def start_model_preload(
    model_name: str,
    quantization: str | None = None,
    use_vad: bool = False,
) -> asyncio.Future:
    """Load an already downloaded model while a recording is still running.

    Otherwise the first transcription loads the model only after stop. A later
    ``load_model`` call waits on the same lock and reuses the cached session.
    """
    future = _submit_model_work(model_name, _preload_downloaded_model, model_name, quantization, use_vad)
    future.add_done_callback(_log_model_preload_result)
    return future


def _open_recognizer(model_name: str, q_label: str, quantization: str | None, use_vad: bool) -> Any:
    if model_name == cohere.MODEL_ID:
        try:
            root = cohere.directory(get_model_cache_dir())
            cohere.verify(root)
        except FileNotFoundError:
            raise FileNotFoundError(cohere.MISSING_ERROR) from None
        except OSError:
            # File-system exceptions can contain a user name or local path.
            raise ValueError(cohere.VERIFICATION_ERROR) from None
        load_onnxruntime()
        from src.cohere_transcribe import CohereTranscribe

        return CohereTranscribe(root, quantization=q_label)

    get_model_cache_dir()  # Apply SCRIBER_MODEL_CACHE before importing the Hub client.
    onnx_asr = _get_onnx_asr()
    model_arg = _resolve_repo_id(model_name, q_label) if q_label == "fp16" else model_name
    model_path = None
    if _uses_archive(model_name, q_label):
        model_arg = _resolve_repo_id(model_name, q_label) or model_name
        model_path = _archive_model_path(model_name, q_label)
    elif _uses_snapshot_path(model_name, q_label):
        model_arg = _resolve_repo_id(model_name, q_label) or model_name
        model_path = _snapshot_model_path(model_name, q_label)

    model = onnx_asr.load_model(model_arg, path=model_path, quantization=quantization)

    if use_vad:
        # Load Silero VAD for handling long audio files
        try:
            vad = onnx_asr.load_vad("silero")
            model = model.with_vad(vad)
            logger.debug("Silero VAD enabled for long audio support")
        except Exception as vad_err:
            logger.warning(f"Could not load VAD, long audio may fail: {vad_err}")
    return model


def _load_model_impl(
    model_name: str = DEFAULT_MODEL,
    quantization: str | None = None,
    use_vad: bool = True,
):
    """Open one local recognizer. Cohere requires a previously verified download."""
    if model_name not in ONNX_MODELS:
        raise ValueError(f"Unknown ONNX model: {model_name}")
    quantization_onnx, q_label = _normalize_quantization(quantization, model_name)
    cache_key = _session_key(model_name, q_label, use_vad)
    if cache_key in _model_cache:
        logger.debug(f"Returning cached model: {cache_key}")
        return _model_cache[cache_key]

    supported = _get_supported_quantizations(model_name)
    if q_label not in supported:
        raise ValueError(f"Quantization not supported for {model_name}: {q_label}")

    logger.info("Loading ONNX model: {} (quantization={})", model_name, q_label)
    try:
        model = _open_recognizer(model_name, q_label, quantization_onnx, use_vad)
        # A concurrent dictation must not force a second multi-GB load for
        # the next meeting track. Only leased models may outlive a switch.
        evicted = []
        with _model_use_lock:
            for key in tuple(_model_cache):
                previous = key.rsplit("_", 2)[0]
                if previous != model_name and _model_users[previous]:
                    _release_on_idle.add(previous)
                else:
                    evicted.append(_model_cache.pop(key))
            _model_cache[cache_key] = model
        evicted.clear()  # Native destructors must not block lease acquisition.
        logger.info(f"Model loaded successfully: {model_name}")
        return model

    except Exception as e:
        logger.error("Failed to load model {} (error_type={})", model_name, type(e).__name__)
        raise


def unload_model(model_name: str | None = None) -> None:
    """
    Unload model(s) from cache to free memory.

    Args:
        model_name: Specific model to unload, or None to unload all
    """
    global _model_cache

    with _model_load_lock:
        if model_name is None:
            _model_cache.clear()
            logger.info("All ONNX models unloaded from cache")
        else:
            keys_to_remove = [k for k in _model_cache if k.startswith(f"{model_name}_")]
            for key in keys_to_remove:
                del _model_cache[key]
            if keys_to_remove:
                logger.info(f"Unloaded model: {model_name}")


def _result_to_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if hasattr(result, "text"):
        return str(result.text or "")
    return str(result or "")


def _recognition_result_to_text(result: Any) -> str:
    direct = _result_to_text(result).strip()
    if isinstance(result, str) or hasattr(result, "text") or result is None:
        return direct
    try:
        iterator = iter(result)
    except TypeError:
        return direct
    segments = (_result_to_text(segment).strip() for segment in iterator)
    return " ".join(filter(None, segments))


def _audio_bytes_to_float32(audio_bytes: bytes, sample_rate: int, channels: int = 1) -> tuple[Any, int]:
    """Decode raw PCM16 or a self-describing WAV into normalized mono model input."""
    if audio_bytes.startswith(b"RIFF") and audio_bytes[8:12] == b"WAVE":
        with wave.open(io.BytesIO(audio_bytes), "rb") as wav:
            return _read_wav_mono(wav, wav.getnframes()), wav.getframerate()
    return _pcm_to_float32(audio_bytes, 2, channels), sample_rate


def _read_wav_mono(wav: wave.Wave_read, frames: int) -> Any:
    """Decode one complete block. Both PCM32 and IEEE float32 use four bytes."""
    import numpy as np

    width, channels = wav.getsampwidth(), wav.getnchannels()
    floating = wav.getformat() == wave.WAVE_FORMAT_IEEE_FLOAT
    if width not in ((4, 8) if floating else (1, 2, 3, 4)) or wav.getframerate() <= 0:
        raise ValueError("Invalid WAV sample width or rate")
    raw = wav.readframes(frames)
    if len(raw) != frames * width * channels:
        raise ValueError("Incomplete WAV audio")
    if not floating:
        return _pcm_to_float32(raw, width, channels)

    samples = np.frombuffer(raw, dtype="<f4" if width == 4 else "<f8")
    if not np.isfinite(samples).all():
        raise ValueError("Non-finite audio samples")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1, dtype=np.float64)
    return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)


def _pcm_to_float32(audio_bytes: bytes, width: int, channels: int) -> Any:
    """Decode interleaved integer PCM without reading the whole source into memory."""
    import numpy as np

    if width == 3:
        # Place the 24 signed bits in the high bytes of a little-endian int32.
        packed = np.frombuffer(audio_bytes, dtype=np.uint8).reshape(-1, 3)
        padded = np.empty((len(packed), 4), dtype=np.uint8)
        padded[:, 0] = 0
        padded[:, 1:] = packed
        pcm = padded.view("<i4").ravel()
        width = 4
    else:
        pcm = np.frombuffer(audio_bytes, dtype={1: "u1", 2: "<i2", 4: "<i4"}[width])
    audio = pcm.astype(np.float32)
    if width == 1:
        audio -= 128
    audio /= 1 << (8 * width - 1)
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    return audio


def _is_riff_wave_file(path: Path) -> bool:
    try:
        with path.open("rb") as source:
            header = source.read(12)
    except OSError:
        return False
    return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"


async def _prepare_onnx_audio_path(audio_path: str | Path) -> tuple[Path, Path | None]:
    """Return a WAV-compatible path and an optional temporary path to remove."""
    source_path = Path(audio_path).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"Audio file not found: {source_path}")
    if await asyncio.to_thread(_is_riff_wave_file, source_path):
        return source_path, None

    ffmpeg = require_media_tool("ffmpeg")
    with tempfile.NamedTemporaryFile(prefix="scriber-onnx-", suffix=".wav", delete=False) as handle:
        prepared_path = Path(handle.name)
    try:
        proc = await asyncio.create_subprocess_exec(
            *wav_pcm_transcode_args(ffmpeg, source_path, prepared_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_subprocess_kwargs(),
        )
        _stdout, stderr = await communicate_or_kill_on_cancel(
            proc,
            max_stdout_bytes=64 * 1024,
            max_stderr_bytes=1024 * 1024,
        )
        if proc.returncode != 0:
            detail = (stderr or b"").decode("utf-8", errors="replace").strip()
            friendly = classify_ffmpeg_stderr(detail)
            raise RuntimeError(f"FFmpeg ONNX audio preparation failed: {friendly or f'exit code {proc.returncode}'}")
        if not prepared_path.is_file() or prepared_path.stat().st_size <= 44:
            raise RuntimeError("FFmpeg ONNX audio preparation produced an empty WAV file.")
        return prepared_path, prepared_path
    except BaseException:
        with contextlib.suppress(OSError):
            prepared_path.unlink(missing_ok=True)
        raise


async def _recognize(
    source: Path | bytes,
    model_name: str,
    language: str,
    quantization: str | None,
    use_vad: bool,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    cleanup_path: Path | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> str:
    """Share recognition, cancellation and ownership of any temporary WAV."""
    cancelled = threading.Event() if model_name == cohere.MODEL_ID else None
    future: asyncio.Future | None = None
    worker_owns_file = False

    def cleanup():
        if cleanup_path is not None:
            with contextlib.suppress(OSError):
                cleanup_path.unlink(missing_ok=True)

    def recognize():
        try:
            if isinstance(source, Path) and model_name == cohere.MODEL_ID:
                # Cohere reads long recordings in bounded blocks.
                result = model.recognize(str(source), **options)
            else:
                if isinstance(source, Path):
                    # onnx-asr's filename reader assumes signed integers for 4/8-byte samples.
                    with wave.open(str(source), "rb") as wav:
                        audio, rate = _read_wav_mono(wav, wav.getnframes()), wav.getframerate()
                else:
                    audio, rate = _audio_bytes_to_float32(source, sample_rate, channels)
                result = model.recognize(audio, sample_rate=rate, **options)
            return _recognition_result_to_text(result)
        finally:
            cleanup()

    try:
        _notify_transcription_progress(on_progress, "Loading model...")
        future = _submit_model_work(model_name, load_model, model_name, quantization, use_vad)
        model = await asyncio.shield(future)
        accepts_language = ONNX_MODELS.get(model_name, {}).get("supports_language_param")
        options: dict[str, Any] = {"language": language if accepts_language and language != "auto" else None}
        if cancelled is not None:
            options["cancelled"] = cancelled

        _notify_transcription_progress(on_progress, "Transcribing...")
        future = _submit_model_work(model_name, recognize)
        worker_owns_file = True
        text = await asyncio.shield(future)
        _notify_transcription_progress(on_progress, "Complete")
        return text
    except asyncio.CancelledError:
        if cancelled is not None:
            cancelled.set()
        if future is not None:
            # A late worker exception has no remaining asyncio waiter.
            future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        raise
    finally:
        if not worker_owns_file:
            cleanup()


async def transcribe_audio(
    audio_path: str,
    model_name: str = DEFAULT_MODEL,
    language: str = "auto",
    quantization: str | None = None,
    use_vad: bool = True,
    on_progress: Callable[[str], None] | None = None,
) -> str:
    """Recognize local audio, converting unsupported containers to a temporary WAV."""
    _notify_transcription_progress(on_progress, "Preparing audio...")
    prepared, temporary = await _prepare_onnx_audio_path(audio_path)
    return await _recognize(
        prepared, model_name, language, quantization, use_vad, cleanup_path=temporary, on_progress=on_progress
    )


async def transcribe_audio_bytes(
    audio_bytes: bytes,
    sample_rate: int = 16000,
    model_name: str = DEFAULT_MODEL,
    language: str = "auto",
    quantization: str | None = None,
    use_vad: bool = False,
    channels: int = 1,
) -> str:
    """Recognize raw interleaved PCM16 or an integer or IEEE float WAV."""
    return await _recognize(
        audio_bytes, model_name, language, quantization, use_vad, sample_rate=sample_rate, channels=channels
    )


def _delete_cohere_model() -> bool:
    # Never scan or delete a shared Hugging Face repository or another revision.
    if not _download_lock.acquire(blocking=False):
        return False
    try:
        with _model_load_lock:
            root = cohere.directory(get_model_cache_dir())
            if not root.is_dir():
                return False
            _model_cache.pop(_session_key(cohere.MODEL_ID, cohere.QUANTIZATION, False), None)
            shutil.rmtree(root)
            _set_download_state(cohere.MODEL_ID, "not_downloaded", 0.0, "Deleted")
            return True
    except (OSError, ValueError) as exc:
        logger.warning("Cannot delete the Cohere model (error_type={})", type(exc).__name__)
        return False
    finally:
        _download_lock.release()


def delete_model(
    model_name: str,
    quantization: str | None = None,
    *,
    reserved: Callable[[str], bool] | None = None,
) -> bool:
    """
    Delete a downloaded model from the cache.

    Args:
        model_name: Name of the model to delete
        quantization: Format to delete. If None, delete all formats for this model.

    Raises:
        ModelBusyError: A recording, recognition job or deletion still owns this model.
    """
    with model_session(model_name, removing=True):
        if reserved is not None and reserved(model_name):
            raise ModelBusyError("This model is reserved for an active recording or import.")
        return _delete_model_files(model_name, quantization)


def _delete_model_files(model_name: str, quantization: str | None) -> bool:
    if model_name not in ONNX_MODELS:
        return False
    if quantization:
        _, requested_quantization = _normalize_quantization(quantization, model_name)
        supported_quantizations = _get_supported_quantizations(model_name)
        if requested_quantization not in supported_quantizations:
            raise ValueError(f"Quantization not supported for {model_name}: {requested_quantization}")
    if is_model_downloading(model_name):
        logger.warning(f"Refusing to delete model while download is active: {model_name}")
        return False
    if model_name == cohere.MODEL_ID:
        return _delete_cohere_model()

    # Unload from memory first
    unload_model(model_name)

    try:
        from huggingface_hub import constants, scan_cache_dir

        repo_ids: list[str] = []
        quantizations_to_delete: list[str]
        if quantization:
            q_label = requested_quantization
            quantizations_to_delete = [q_label]
            repo_id = _resolve_repo_id(model_name, q_label)
            if repo_id:
                repo_ids.append(repo_id)
        else:
            quantizations_to_delete = _get_supported_quantizations(model_name)
            repo_ids.append(ONNX_MODELS[model_name]["hf_repo"])
            for repo_id in (ONNX_MODELS[model_name].get("hf_repo_by_quantization") or {}).values():
                if repo_id not in repo_ids:
                    repo_ids.append(repo_id)

        deleted = False
        if any(_uses_archive(model_name, q_label) for q_label in quantizations_to_delete):
            for q_label in quantizations_to_delete:
                if _uses_archive(model_name, q_label):
                    extract_dir = _archive_extract_dir(model_name, q_label)
                    if extract_dir.exists():
                        shutil.rmtree(extract_dir, ignore_errors=False)
                        deleted = True

        for cache_dir in _candidate_cache_dirs():
            try:
                cache_info = scan_cache_dir(cache_dir=cache_dir)
            except Exception:
                continue
            for repo in cache_info.repos:
                if repo.repo_id in repo_ids:
                    for revision in repo.revisions:
                        try:
                            cache_info.delete_revisions(revision.commit_hash).execute()
                            deleted = True
                        except Exception as exc:
                            logger.warning(f"Failed to delete revision {revision.commit_hash}: {exc}")

        if not deleted:
            # Fallback: delete repo folders directly if cache metadata isn't available.
            fallback_dirs: list[Path] = []
            for cache_dir in _candidate_cache_dirs():
                if cache_dir is None:
                    continue
                fallback_dirs.append(Path(cache_dir))
            try:
                fallback_dirs.append(Path(constants.HF_HUB_CACHE))
            except Exception as exc:
                logger.debug("Hugging Face fallback cache lookup failed: {}", type(exc).__name__)

            for repo_id in repo_ids:
                repo_folder_name = f"models--{repo_id.replace('/', '--')}"
                for root in fallback_dirs:
                    repo_path = root / repo_folder_name
                    if repo_path.exists():
                        try:
                            shutil.rmtree(repo_path, ignore_errors=False)
                            deleted = True
                        except Exception as exc:
                            logger.warning(f"Failed to delete repo folder {repo_path}: {exc}")

        if deleted:
            logger.info(f"Deleted model from cache: {model_name}")
            for q_label in quantizations_to_delete:
                _set_download_state(
                    model_name,
                    "not_downloaded",
                    0.0,
                    "Deleted",
                    quantization=q_label,
                )
        return deleted

    except Exception as e:
        logger.error(f"Failed to delete model {model_name}: {e}")
        return False
