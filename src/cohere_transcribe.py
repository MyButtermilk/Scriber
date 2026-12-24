"""Local CPU inference for the pinned Cohere Transcribe 2 Q4 ONNX export.

The model manager owns download and integrity checks. Only the installed
preprocessor, two local graphs and the snapshot's JSON data are used here.
"""

from __future__ import annotations

import json
import os
import threading
import wave
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import onnxruntime as ort
from onnx_asr.preprocessors import Preprocessor, PreprocessorRuntimeConfig

_RATE = 16_000
# The Q4 graphs use 30 s clips. Split at quiet points like the buffered
# service instead of replaying the source processor's overlapping windows.
_MAX_SAMPLES = 30 * _RATE
_MIN_TAIL = _RATE // 5
_WINDOW = _RATE // 10
_KEYS = [f"{kind}_{layer}" for layer in range(8) for kind in ("k", "v")]
_CROSS = [f"cross_{key}" for key in _KEYS]
_PAST = [f"past_{key}" for key in _KEYS]
_DECODER_OUTPUTS = ["logits", *(f"present_{key}" for key in _KEYS)]


def _speech_threads() -> int:
    """Use half of the logical processors, from 2 up to the measured 12.

    Dictation waits for this result. The other half stays free for the app the
    user is typing in, and idle workers sleep because spinning is off.
    """
    return min(12, max(2, (os.process_cpu_count() or 2) // 2))


class _CpuOptions(PreprocessorRuntimeConfig):
    enable_fallback: bool


def _session_options(threads: int) -> ort.SessionOptions:
    options = ort.SessionOptions()
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    options.log_severity_level = 4
    return options


def _cpu_options(threads: int) -> _CpuOptions:
    # ORT's provider fallback prints the raw exception before retrying. CPU
    # is already the only provider, so there is no alternate device to try.
    return {"sess_options": _session_options(threads), "providers": ["CPUExecutionProvider"], "enable_fallback": False}


def create_preprocessor() -> Preprocessor:
    """Open the bundled feature extractor without resolving any model weights."""
    return Preprocessor("nemo128", _cpu_options(1))


def _load_graph(path: Path) -> ort.InferenceSession:
    return ort.InferenceSession(str(path), **_cpu_options(_speech_threads()))


class _Tokenizer:
    """Decode the export's BPE pieces directly. No tokenizer runtime or Hub calls."""

    def __init__(self, path: Path):
        data = json.loads((path / "tokenizer.json").read_bytes())
        vocab: dict[str, int] = data["model"]["vocab"]
        added = {item["id"] for item in data["added_tokens"] if item.get("special")}
        self._pieces = [b""] * len(vocab)
        for token, index in vocab.items():
            if index in added:
                continue
            if len(token) == 6 and token.startswith("<0x") and token.endswith(">"):
                self._pieces[index] = bytes([int(token[3:5], 16)])
            else:
                self._pieces[index] = token.replace("▁", " ").encode()

        processor = json.loads((path / "processor_config.json").read_bytes())
        languages = processor["prompt_slots"]["language"]
        self._prefix = [
            vocab[token] for token in ("▁", "<|startofcontext|>", "<|startoftranscript|>", "<|pnc|>", "<|verbatim|>")
        ]
        self._languages = {code: vocab[f"<|{code}|>"] for code in languages["values"]}
        self._auto = vocab["<|unklang|>"]
        self.eos = vocab["<|endoftext|>"]

    def prompt(self, language: str | None) -> np.ndarray:
        code = (language or "").strip().lower().replace("_", "-").split("-", 1)[0]
        return np.array([[*self._prefix, self._languages.get(code, self._auto)]], dtype=np.int64)

    def decode(self, tokens: list[int]) -> str:
        # A UTF-8 character may span several consecutive <0xXX> tokens.
        return b"".join(self._pieces[index] for index in tokens).decode("utf-8", errors="replace").strip()


def _audio_blocks(audio: str | Path | np.ndarray, sample_rate: int) -> Iterator[tuple[np.ndarray, int]]:
    if isinstance(audio, (str, Path)):
        from src.onnx_stt import _read_wav_mono

        with wave.open(str(audio), "rb") as wav:
            rate, channels = wav.getframerate(), wav.getnchannels()
            if rate <= 0:
                raise ValueError("Invalid WAV sample rate")
            remaining = wav.getnframes()
            while remaining:
                frames = min(remaining, 10 * rate, 1_000_000 // channels)
                yield _read_wav_mono(wav, frames), rate
                remaining -= frames
        return
    if sample_rate <= 0 or audio.ndim != 1 or audio.dtype.kind != "f":
        raise ValueError("Expected normalized mono audio")
    size = min(10 * sample_rate, 1_000_000)
    for start in range(0, audio.size, size):
        yield np.ascontiguousarray(audio[start : start + size], dtype=np.float32), sample_rate


def _resampled_blocks(audio: str | Path | np.ndarray, sample_rate: int) -> Iterator[np.ndarray]:
    stream = None
    for samples, rate in _audio_blocks(audio, sample_rate):
        if not np.isfinite(samples).all():
            raise ValueError("Non-finite audio samples")
        if rate == _RATE:
            yield samples
            continue
        if stream is None:
            import soxr  # type: ignore[import-untyped]  # Pipecat dependency, no py.typed marker.

            stream = soxr.ResampleStream(rate, _RATE, 1)
        yield stream.resample_chunk(samples)
    if stream is not None:
        yield stream.resample_chunk(np.empty(0, dtype=np.float32), last=True)


def _chunks(audio: str | Path | np.ndarray, sample_rate: int) -> Iterator[np.ndarray]:
    """Use every sample once, cutting inside the quietest 100 ms of the last 10 s."""
    blocks = []
    length = 0
    for block in _resampled_blocks(audio, sample_rate):
        if not block.size:
            continue
        blocks.append(block)
        length += block.size
        if length <= _MAX_SAMPLES:
            continue
        samples = np.concatenate(blocks)
        # Leave enough for the final clip even when only just over the limit.
        boundary = min(_MAX_SAMPLES, length - _MIN_TAIL)
        tail = samples[boundary - 10 * _RATE : boundary].reshape(-1, _WINDOW)
        energies = np.square(tail).sum(axis=1)
        cut = boundary - int(np.argmin(energies[::-1])) * _WINDOW - _WINDOW // 2
        yield samples[:cut]
        blocks = [samples[cut:]]
        length -= cut
    if length:
        yield blocks[0] if len(blocks) == 1 else np.concatenate(blocks)


class CohereTranscribe:
    """An onnx_asr-compatible recognizer with one shared pair of CPU sessions."""

    def __init__(self, model_path: str | Path, *, quantization: str = "q4"):
        if quantization != "q4":
            raise ValueError("Cohere Transcribe 2 requires Q4")
        path = Path(model_path)
        self._lock = threading.Lock()
        try:
            self._tokenizer = _Tokenizer(path)
            self._preprocess = create_preprocessor()
            self._encoder = _load_graph(path / "onnx" / "encoder_q4.onnx")
            self._decoder = _load_graph(path / "onnx" / "decoder_q4.onnx")
            self._encoder_options = ort.RunOptions()
            self._encoder_options.only_execute_path_to_fetches = True
        except Exception as exc:
            # The caller logs the error. ORT and file exceptions can include
            # local paths, so expose only the failure category.
            raise RuntimeError(f"Could not load local Cohere Transcribe 2 ({type(exc).__name__})") from None

    def recognize(
        self,
        audio: str | Path | np.ndarray,
        *,
        sample_rate: int = _RATE,
        language: str | None = None,
        cancelled: threading.Event | None = None,
    ) -> str:
        parts = []
        try:
            prompt = self._tokenizer.prompt(language)
            for samples in _chunks(audio, sample_rate):
                if not samples.any():
                    continue
                # Bound activation memory if two Scriber workers share the model.
                with self._lock:
                    if cancelled is not None and cancelled.is_set():
                        return ""
                    text = self._recognize_chunk(samples, prompt, cancelled)
                if cancelled is not None and cancelled.is_set():
                    return ""
                if text:
                    parts.append(text)
        except Exception as exc:
            raise RuntimeError(f"Local Cohere transcription failed ({type(exc).__name__})") from None
        return " ".join(parts)

    def _recognize_chunk(self, samples: np.ndarray, prompt: np.ndarray, cancelled: threading.Event | None) -> str:
        if samples.size < _MIN_TAIL:
            samples = np.pad(samples, (0, _MIN_TAIL - samples.size))
        # Bundled nemo128 matches this export's inference front end (no
        # training dither). Trim the padded frame, then transpose to [1,T,128].
        mel, lengths = self._preprocess(samples[None, :], np.array([samples.size], dtype=np.int64))
        features = np.ascontiguousarray(mel[:, :, : int(lengths[0])].transpose(0, 2, 1))
        # Fetch only the cross-attention cache, never the large timestamp heads.
        cross = self._encoder.run(_CROSS, {"input_features": features}, self._encoder_options)
        feed = dict(zip(_CROSS, cross, strict=True))
        feed["input_ids"] = prompt
        feed.update(dict.fromkeys(_PAST, np.empty((1, 4, 0, 128), dtype=np.float32)))
        tokens: list[int] = []
        # generation_config.json caps this export at 512 tokens including the prompt.
        for _ in range(512 - prompt.shape[1]):
            # A cancelled dictation must not keep decoding a long buffer or
            # block the next job behind this session's lock.
            if cancelled is not None and cancelled.is_set():
                return ""
            logits, *present = self._decoder.run(_DECODER_OUTPUTS, feed)
            scores = logits[0, -1]
            token = int(np.argmax(scores))
            if not np.isfinite(scores[token]):
                raise ValueError("Invalid decoder logits")
            if token == self._tokenizer.eos:
                return self._tokenizer.decode(tokens)
            tokens.append(token)
            feed["input_ids"] = np.array([[token]], dtype=np.int64)
            feed.update(zip(_PAST, present, strict=True))
        raise ValueError("Cohere decoder did not reach the end of the clip")
