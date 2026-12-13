"""Pinned, data-only Cohere Transcribe 2 Q4 assets owned by Scriber."""

from __future__ import annotations

import hashlib
from pathlib import Path

MODEL_ID = "cohere-transcribe-2"
REPO = "ryusei-46/cohere-transcribe-2-ONNX"
REVISION = "e801bb77ee513e893d351fc9690a3dc60a892dfe"
QUANTIZATION = "q4"
LANGUAGES = ["ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"]
# Exact lengths let the download report bytes without querying a mutable branch.
# Neither the export scripts nor the optional alignment tokenizer are needed.
FILES = {
    "LICENSE": (11358, "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
    "config.json": (1938, "ef82fbeab78cb16d616784ca68a0b718c1fefde75bb22de1703fb7a9fa006a68"),
    "generation_config.json": (250, "66f1c7bee7c16a0ec29b660a9c178693aa3aebc527b5b49491eae5485f947bf4"),
    "processor_config.json": (1187, "c6b8badb39b4621af0348edf9c2fca088ff178d8b6e664933c5023ced493b773"),
    "special_tokens_map.json": (4086, "d385b32b139031cd70ae6d5010b6ad47803e4e5e672418a8e2a10353eddb09bf"),
    "tokenizer.json": (1816684, "e1d0e811976d86979b8d4320d26b52c626b45588b1d9bb39846613bdb054fee5"),
    "tokenizer_config.json": (4238, "9acb489676f6933e83f121cb0974d1f055b283dca5b7bf7c99cc647c7942abc3"),
    "onnx/decoder_q4.onnx": (151314544, "3fa81af13e20a0ddff133b9afbf5eb3449fa0e929a89280b0644aee7f69d31f7"),
    "onnx/encoder_q4.onnx": (1266173818, "ee1f7fe0e3198911a9ac6db7deda2927b4e5806d98aeb04f755a0cdad498f4b6"),
}
DOWNLOAD_ERROR = "Download failed. Check your internet connection and available disk space."
MISSING_ERROR = "Download Cohere Transcribe 2 in Settings before using it offline."
VERIFICATION_ERROR = "Model verification failed. Download the model again."
_MARKER = ".scriber-verified"


def default_quantization(model_id: str, configured: str | None = None) -> str:
    """Pick a compatible fallback when the caller supplied no explicit format."""
    if model_id == MODEL_ID:
        return QUANTIZATION
    return configured if configured and configured.lower() != QUANTIZATION else "int8"


def directory(cache_dir: Path) -> Path:
    # Never follow a redirected model folder during download or deletion.
    parent = cache_dir / "scriber-extracted"
    root = parent / f"{MODEL_ID}-{QUANTIZATION}-{REVISION}"
    if root.resolve() != cache_dir.resolve() / parent.name / root.name:
        raise ValueError(VERIFICATION_ERROR)
    return root


def _fingerprint(root: Path) -> str:
    fields = [REVISION]
    for name, (size, _) in FILES.items():
        stat = _asset(root, name).stat()
        if stat.st_size != size:
            raise ValueError(VERIFICATION_ERROR)
        fields.append(f"{stat.st_size}:{stat.st_mtime_ns}")
    return "\n".join(fields)


def installed(root: Path) -> bool:
    """Cheap polling only. An install marker never authorizes inference by itself."""
    try:
        return _asset(root, _MARKER).read_text(encoding="ascii") == _fingerprint(root)
    except OSError, ValueError:
        return False


def _asset(root: Path, name: str) -> Path:
    path = root / name
    if path.is_symlink() or path.parent.is_symlink() or path.parent.is_junction():
        raise ValueError(VERIFICATION_ERROR)
    return path


def matches(root: Path, name: str) -> bool:
    size, digest = FILES[name]
    path = _asset(root, name)
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def verify(root: Path, *, publish: bool = False) -> None:
    """Hash every input before a cold session and before publishing a completed download."""
    marker = _asset(root, _MARKER)
    if not publish and not installed(root):
        raise FileNotFoundError(MISSING_ERROR)
    if not all(matches(root, name) for name in FILES):
        marker.unlink(missing_ok=True)
        raise ValueError(VERIFICATION_ERROR)
    if publish:
        marker.write_text(_fingerprint(root), encoding="ascii")
