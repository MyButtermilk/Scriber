"""Cohere V2 Q4 offline inference on synthetic audio and bounded, local fake graphs."""

from __future__ import annotations

import json
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import onnxruntime as ort
import pytest

from src import cohere_transcribe as cohere

_RATE = 16_000
_PAIRS = [f"{kind}_{layer}" for layer in range(8) for kind in ("k", "v")]
_CROSS = [f"cross_{key}" for key in _PAIRS]
_OUTPUTS = ["logits", *(f"present_{key}" for key in _PAIRS)]
# Token IDs from the pinned export, including an unsupported language in
# the shared vocabulary. No tokenizer package or downloaded weights needed.
_LANGUAGES = {
    "ar": 28,
    "de": 76,
    "el": 77,
    "en": 62,
    "es": 169,
    "fr": 69,
    "it": 97,
    "ja": 98,
    "ko": 110,
    "nl": 60,
    "pl": 148,
    "pt": 149,
    "vi": 194,
    "zh": 50,
}
_HALLO = [4565, 13774, 1089]


@pytest.fixture(scope="module")
def model_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("local-cohere")
    special = {
        1: "<|nospeech|>",
        3: "<|endoftext|>",
        4: "<|startoftranscript|>",
        5: "<|pnc|>",
        7: "<|startofcontext|>",
        21: "<|unklang|>",
        155: "<|ru|>",
        221: "<|verbatim|>",
        **{index: f"<|{code}|>" for code, index in _LANGUAGES.items()},
    }
    words = {
        4565: "▁Ha",
        13774: "l",
        1089: "lo",
        3214: "▁Gr",
        450: "<0xC3>",
        443: "<0xBC>",
        6649: "ße",
        13943: "!",
        13764: "▁",
    }
    pieces = special | words
    data = {
        "added_tokens": [{"id": key, "special": True} for key in special],
        "model": {"vocab": {pieces.get(i, f"piece{i}"): i for i in range(16_384)}},
    }
    (directory / "tokenizer.json").write_text(json.dumps(data), encoding="utf-8")
    processor = {"prompt_slots": {"language": {"values": list(_LANGUAGES), "auto": "unklang"}}}
    (directory / "processor_config.json").write_text(json.dumps(processor), encoding="utf-8")
    return directory


class _Graphs:
    """Small CPU graph doubles that verify KV ownership, lengths and order at every step."""

    def __init__(self):
        self.loaded = []
        self.tokens = [76, *_HALLO, 3214, 450, 443, 6649, 13943, 3]
        self.prompts = []
        self.features = []

    def load(self, path: Path):
        self.loaded.append(path)
        return SimpleNamespace(run=self.encode if path.name.startswith("encoder") else self.decode)

    def encode(self, names, feed, options):
        assert names == _CROSS and options.only_execute_path_to_fetches
        assert set(feed) == {"input_features"}
        features = feed["input_features"]
        assert features.dtype == np.float32 and features.flags.c_contiguous
        assert features.shape[0] == 1 and features.shape[2] == 128
        assert 1 <= features.shape[1] <= 3_000
        assert np.isfinite(features).all()
        self.features.append(features)
        self.step = self.past_length = 0
        self.cross = [np.full((1, 8, 2, 128), i, dtype=np.float32) for i in range(16)]
        return self.cross

    def decode(self, names, feed):
        assert names == _OUTPUTS
        assert len(feed) == 33
        ids = feed["input_ids"]
        assert ids.dtype == np.int64
        if self.step == 0:
            assert ids.shape == (1, 6)
            self.prompts.append(ids[0].tolist())
        else:
            assert ids.tolist() == [[self.tokens[self.step - 1]]]
        for index, key in enumerate(_PAIRS):
            assert feed[f"cross_{key}"] is self.cross[index]
            cache = feed[f"past_{key}"]
            assert cache.shape == (1, 4, self.past_length, 128) and cache.dtype == np.float32
            if self.step:
                assert cache is self.present[index]
        self.past_length += ids.size
        self.present = [np.broadcast_to(np.float32(i), (1, 4, self.past_length, 128)) for i in range(16)]
        scores = np.zeros((1, ids.size, 16_384), dtype=np.float32)
        scores[0, -1, self.tokens[self.step]] = 5
        self.step += 1
        return [scores, *self.present]


@pytest.fixture
def graphs(monkeypatch):
    pair = _Graphs()
    monkeypatch.setattr(cohere, "_load_graph", pair.load)
    return pair


@pytest.fixture
def model(model_dir, graphs):
    return cohere.CohereTranscribe(model_dir, quantization="q4")


def _reference_features(audio: np.ndarray) -> np.ndarray:
    """Unbatched short-fixture implementation of the published 128-bin front end."""
    preemphasized = audio.copy()
    preemphasized[1:] -= 0.97 * audio[:-1]
    padded = np.pad(preemphasized, (256, 256))
    frames = np.lib.stride_tricks.sliding_window_view(padded, 512)[::160]
    power = np.abs(np.fft.rfft(frames * np.pad(np.hanning(400), (56, 56)))) ** 2
    log_step = np.log(6.4) / 27
    mels = np.linspace(0, 15 + np.log(8) / log_step, 130)
    centers = np.where(mels < 15, mels * 200 / 3, 1000 * np.exp(log_step * (mels - 15)))
    hz = np.fft.rfftfreq(512, 1 / 16_000)
    lower = (hz[:, None] - centers[:-2]) / np.diff(centers)[:-1]
    upper = (centers[2:] - hz[:, None]) / np.diff(centers)[1:]
    filters = np.maximum(0, np.minimum(lower, upper)) * 2 / (centers[2:] - centers[:-2])
    log_mel = np.log(power[:-1] @ filters + 2**-24)
    return (log_mel - log_mel.mean(axis=0)) / (log_mel.std(axis=0, ddof=1) + 1e-5)


def test_cpu_preprocessing_greedy_decode_and_utf8_byte_fallback(model_dir, model, graphs):
    audio = np.random.default_rng(42).normal(size=16_037).astype(np.float32) * 0.025
    expected = _reference_features(audio)
    assert model.recognize(audio, language="de_DE") == "Hallo Grüße!"
    assert model.recognize(audio, language="de") == "Hallo Grüße!"
    assert graphs.loaded == [model_dir / "onnx/encoder_q4.onnx", model_dir / "onnx/decoder_q4.onnx"]
    assert graphs.prompts == [[13764, 7, 4, 5, 221, 76]] * 2
    np.testing.assert_allclose(graphs.features[0][0], expected, rtol=0.0001, atol=0.0001)
    np.testing.assert_array_equal(graphs.features[0], graphs.features[1])


@pytest.mark.parametrize(("logical", "threads"), [(None, 2), (1, 2), (4, 2), (8, 4), (16, 8), (24, 12), (64, 12)])
def test_speech_graphs_use_half_of_the_logical_processors(monkeypatch, logical, threads):
    monkeypatch.setattr(cohere.os, "process_cpu_count", lambda: logical)
    assert cohere._speech_threads() == threads


def test_cpu_only_sessions_dont_spin_retry_or_print_native_errors(model_dir, monkeypatch):
    seen = []
    monkeypatch.setattr(cohere.os, "process_cpu_count", lambda: 16)

    def create(path, *, sess_options, providers, enable_fallback=True, **_kwargs):
        assert enable_fallback is False
        assert providers == ["CPUExecutionProvider"]
        assert sess_options.execution_mode == ort.ExecutionMode.ORT_SEQUENTIAL
        assert sess_options.intra_op_num_threads == (1 if isinstance(path, bytes) else 8)
        assert sess_options.inter_op_num_threads == 1
        assert sess_options.log_severity_level == 4
        for kind in ("intra_op", "inter_op"):
            assert sess_options.get_session_config_entry(f"session.{kind}.allow_spinning") == "0"
        seen.append("preprocessor" if isinstance(path, bytes) else Path(path).name)

    monkeypatch.setattr(ort, "InferenceSession", create)
    cohere.CohereTranscribe(model_dir)
    assert seen == ["preprocessor", "encoder_q4.onnx", "decoder_q4.onnx"]


def test_regional_codes_and_unavailable_languages_stay_on_same_local_model(model, graphs):
    samples = np.array([0.3], dtype=np.float32)
    graphs.tokens = [1, 3]  # <|nospeech|> is a control token, not transcript text.
    for language in (*_LANGUAGES, " pt-BR ", "EN_us", None, "auto", "", "ru"):
        assert model.recognize(samples, language=language) == ""
    # Russian has a token in the multilingual vocabulary but is not one of
    # the supported languages in processor_config.json for this generation.
    assert [prompt[-1] for prompt in graphs.prompts] == [*_LANGUAGES.values(), 149, 62, 21, 21, 21, 21]
    assert len(graphs.loaded) == 2


def test_empty_and_zero_audio_returns_no_text_without_graph_inference(model, graphs):
    assert model.recognize(np.empty(0, dtype=np.float32)) == ""
    assert model.recognize(np.zeros(33 * _RATE, dtype=np.float32)) == ""
    assert not graphs.features and not graphs.prompts


def test_long_audio_splits_in_quiet_windows_without_losing_or_repeating_samples():
    audio = np.arange(93 * _RATE + 7, dtype=np.float32) / (100 * _RATE) + 0.1
    audio[24 * _RATE : 24 * _RATE + 1_600] = 0
    clips = list(cohere._chunks(audio, _RATE))
    assert len(clips) > 3
    assert clips[0].size == 24 * _RATE + 800
    assert all(3_200 <= clip.size <= 30 * _RATE for clip in clips)
    np.testing.assert_array_equal(np.concatenate(clips), audio)


def test_just_over_the_limit_preserves_the_end_and_starts_a_fresh_decoder(model, graphs):
    audio = np.full(30 * _RATE + 1, 0.15, dtype=np.float32)
    clips = list(cohere._chunks(audio, _RATE))
    assert len(clips) == 2 and clips[-1].size >= 3_200
    np.testing.assert_array_equal(np.concatenate(clips), audio)
    graphs.tokens = [*_HALLO, 3]
    assert model.recognize(audio, language="de-DE") == "Hallo Hallo"
    assert graphs.prompts == [[13764, 7, 4, 5, 221, 76]] * 2


def test_cancel_stops_at_the_next_decoder_step_without_emitting_partial_text(model, graphs, monkeypatch):
    audio = np.full(64 * _RATE, 0.1, dtype=np.float32)
    stop = threading.Event()

    def cancel_after_first_token(names, feed):
        result = graphs.decode(names, feed)
        stop.set()
        return result

    monkeypatch.setattr(model._decoder, "run", cancel_after_first_token)
    assert model.recognize(audio, cancelled=stop) == ""
    assert len(graphs.features) == 1
    assert graphs.step == 1
    assert model.recognize(audio, cancelled=stop) == ""
    assert len(graphs.features) == 1
    # Cancellation is per request, including the next call on the same pair of graphs.
    monkeypatch.setattr(model._decoder, "run", graphs.decode)
    graphs.tokens = [*_HALLO, 3]
    assert model.recognize(audio[:_RATE]) == "Hallo"


def test_full_30_second_clip_sends_exactly_the_3000_valid_frames(model, graphs):
    audio = np.random.default_rng(42).normal(size=30 * _RATE).astype(np.float32) * 0.02
    assert model.recognize(audio) == "Hallo Grüße!"
    (features,) = graphs.features
    assert features.shape == (1, 3_000, 128)


def _write_wav(path, samples: np.ndarray, rate=_RATE):
    with wave.open(str(path), "wb") as file:
        file.setnchannels(samples.shape[1])
        file.setsampwidth(2)
        file.setframerate(rate)
        file.writeframes(samples.astype("<i2").tobytes())


def test_wav_path_resamples_stereo_across_reads_and_flushes_the_tail(tmp_path, model, graphs, monkeypatch):
    import soxr  # type: ignore[import-untyped]  # Pipecat dependency, no py.typed marker.

    rate = 44_100
    path = tmp_path / "synthetic.wav"
    pcm = np.random.default_rng(42).integers(-2_000, 2_000, size=(rate * 11 + 31, 2), dtype=np.int16)
    _write_wav(path, pcm, rate)
    expected = soxr.resample(pcm.astype(np.float32).mean(axis=1) / 32768, rate, _RATE)
    consumed = []
    readframes = wave.Wave_read.readframes

    def read(wav, count):
        assert 0 < count <= 10 * rate
        consumed.append(count)
        return readframes(wav, count)

    monkeypatch.setattr(wave.Wave_read, "readframes", read)
    (samples,) = cohere._chunks(path, _RATE)
    assert sum(consumed) == len(pcm) and len(consumed) >= 2
    np.testing.assert_allclose(samples, expected, rtol=1e-5, atol=1e-6)
    assert model.recognize(str(path), language="de") == "Hallo Grüße!"
    assert graphs.features[0].shape == (1, len(expected) // 160, 128)


def test_corrupt_wav_rate_cannot_start_a_zero_length_read_loop(tmp_path):
    path = tmp_path / "damaged.wav"
    _write_wav(path, np.ones((100, 1)))
    raw = bytearray(path.read_bytes())
    raw[24:28] = bytes(4)
    path.write_bytes(raw)
    with pytest.raises((ValueError, wave.Error)):
        next(cohere._audio_blocks(path, _RATE))


def test_short_read_does_not_return_a_partial_transcript_or_log_the_path(tmp_path, model, graphs):
    path = tmp_path / "private-title.wav"
    _write_wav(path, np.ones((400, 1)))
    path.write_bytes(path.read_bytes()[:-2])
    with pytest.raises(RuntimeError, match="Local Cohere") as failure:
        model.recognize(path)
    assert "private-title" not in str(failure.value)
    assert not graphs.features


def test_no_automatic_repetition_or_partial_text_if_decoder_does_not_finish(model, graphs):
    graphs.tokens = [4565] * 512
    with pytest.raises(RuntimeError, match="Local Cohere"):
        model.recognize(np.ones(4_000, dtype=np.float32))
    assert graphs.step == 512 - len(graphs.prompts[0])
    assert len(graphs.features) == 1


def test_invalid_samples_never_reach_local_graphs(model, graphs):
    for bad in (np.array([np.nan]), np.array([float("inf")]), np.ones((10, 2)), np.ones(10, dtype=np.int16)):
        with pytest.raises(RuntimeError, match="Local Cohere"):
            model.recognize(bad)
    assert not graphs.features


def test_runtime_failures_disclose_neither_model_paths_nor_audio(model_dir, graphs, monkeypatch, capsys):
    def fail(*args):
        raise ValueError("private-location-and-audio")

    def synthetic_features(*args):
        return np.ones((1, 128, 25), dtype=np.float32), np.array([25])

    monkeypatch.setattr(cohere, "Preprocessor", lambda *_: synthetic_features)
    model = cohere.CohereTranscribe(model_dir)
    monkeypatch.setattr(cohere, "_load_graph", fail)
    with pytest.raises(RuntimeError, match="Could not load") as loading:
        cohere.CohereTranscribe(model_dir)
    assert "private" not in str(loading.value)
    monkeypatch.setattr(model._decoder, "run", fail)
    with pytest.raises(RuntimeError, match="Local Cohere") as processing:
        model.recognize(np.ones(4_000, dtype=np.float32))
    assert "private" not in str(processing.value)
    captured = capsys.readouterr()
    assert "private" not in captured.err + captured.out


def test_unavailable_precision_is_rejected_before_loading_weights(model_dir, graphs):
    with pytest.raises(ValueError, match="Q4"):
        cohere.CohereTranscribe(model_dir, quantization="int8")
    assert not graphs.loaded
