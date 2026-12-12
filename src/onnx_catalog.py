"""Static speech model catalog shared by settings, the runtime and browser fixtures."""

from __future__ import annotations

from typing import Any

from src import cohere_model as cohere


class ModelBusyError(RuntimeError):
    """A model is reserved by a transcription or is being removed."""


_NEMO_LANGUAGES = [
    "bg",
    "hr",
    "cs",
    "da",
    "nl",
    "en",
    "et",
    "fi",
    "fr",
    "de",
    "el",
    "hu",
    "it",
    "lv",
    "lt",
    "mt",
    "pl",
    "pt",
    "ro",
    "sk",
    "sl",
    "es",
    "sv",
    "ru",
    "uk",
]

ONNX_MODELS: dict[str, dict[str, Any]] = {
    "nemo-canary-1b-v2": {
        "name": "Canary 1B v2",
        "description": "NVIDIA Canary - Best accuracy, multilingual (25 European languages)",
        "languages": _NEMO_LANGUAGES.copy(),
        # Approx sizes from HF repo file list (int8 vs full precision)
        "size_mb": 1030,
        "size_mb_by_quantization": {
            "int8": 1030,
            "fp32": 3961,
        },
        "supported_quantizations": ["int8", "fp32"],
        "supports_timestamps": True,
        "supports_language_param": True,
        "hf_repo": "istupakov/canary-1b-v2-onnx",
    },
    "nemo-parakeet-tdt-0.6b-v3": {
        "name": "Parakeet TDT v3",
        "description": "NVIDIA Parakeet - Fast, 25 European languages incl. German",
        "languages": _NEMO_LANGUAGES.copy(),
        # Approx sizes from HF repo file list (int8 vs full precision)
        "size_mb": 670,
        "size_mb_by_quantization": {
            "int8": 670,
            "fp16": 1280,
            "fp32": 2555,
        },
        "supported_quantizations": ["int8", "fp16", "fp32"],
        "supports_timestamps": True,
        "supports_language_param": False,  # Parakeet auto-detects language
        "hf_repo": "istupakov/parakeet-tdt-0.6b-v3-onnx",
        "hf_repo_by_quantization": {
            "fp16": "grikdotnet/parakeet-tdt-0.6b-fp16",
        },
    },
    "parakeet-primeline": {
        "name": "Parakeet Primeline (DE)",
        "description": "German-focused Primeline Parakeet ONNX export",
        "languages": ["de"],
        "size_mb": 2432,
        "size_mb_by_quantization": {
            "int8": 890,
            "fp32": 2432,
        },
        "supported_quantizations": ["int8", "fp32"],
        "supports_timestamps": True,
        "supports_language_param": False,
        "hf_repo": "geier/deskscribe-parakeet-primeline-onnx",
        "hf_repo_by_quantization": {
            "int8": "Buttermilk03/parakeet-primeline-onnx",
        },
        "source_hf_repo": "primeline/parakeet-primeline",
        "load_from_archive": True,
        "archive_quantizations": ["fp32"],
        "load_from_snapshot_quantizations": ["int8"],
        "archive": "parakeet-primeline-onnx-v1.zip",
        "manifest": "parakeet-primeline-onnx-v1.manifest.json",
        "sha256_file": "parakeet-primeline-onnx-v1.zip.sha256",
        "sha256": "a75a87c815f8cd6cb66de1d9462db6b719b97070e6e6a5716408bf4b5c1c46aa",
        "archive_version": "v1",
        "archive_model_files": [
            "encoder-model.onnx",
            "decoder_joint-model.onnx",
        ],
        "archive_common_files": [
            "vocab.txt",
            "config.json",
            "MODEL_LICENSE.md",
            "mel_fbanks_nemo128.bin",
        ],
    },
    cohere.MODEL_ID: {
        "name": "Cohere Transcribe 2",
        "description": "Cohere Transcribe 2 – 14 languages with automatic language detection (Q4)",
        "languages": cohere.LANGUAGES.copy(),
        "size_mb": 1420,
        "size_mb_by_quantization": {cohere.QUANTIZATION: 1420},
        "supported_quantizations": [cohere.QUANTIZATION],
        "supports_timestamps": False,
        "supports_language_param": True,
        "hf_repo": cohere.REPO,
        "runtime": "onnxruntime",
    },
}

DEFAULT_MODEL = "nemo-parakeet-tdt-0.6b-v3"


def model_metadata(model_id: str) -> dict[str, Any]:
    """Project public fields without loading a runtime or inspecting the user's cache."""
    info = ONNX_MODELS[model_id]
    return {
        "id": model_id,
        "name": info["name"],
        "description": info["description"],
        "languages": info["languages"],
        "runtime": info.get("runtime", "onnx_asr"),
        "hfRepo": info.get("hf_repo", ""),
        "hfRepoByQuantization": info.get("hf_repo_by_quantization", {}),
        "localDirName": info.get("local_dir_name", ""),
        "sizeMb": info["size_mb"],
        "sizeMbByQuantization": info.get("size_mb_by_quantization", {}),
        "supportedQuantizations": info.get("supported_quantizations", ["int8", "fp32"]),
    }
