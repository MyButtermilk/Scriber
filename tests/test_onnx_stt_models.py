import asyncio
import hashlib
import io
import json
import sys
import threading
import types
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

import src.onnx_stt as onnx_stt
from src import cohere_transcribe


def test_primeline_model_advertises_uploaded_quantizations():
    info = onnx_stt.get_model_info("parakeet-primeline")

    assert info is not None
    assert info["hf_repo"] == "geier/deskscribe-parakeet-primeline-onnx"
    assert info["hf_repo_by_quantization"]["int8"] == "Buttermilk03/parakeet-primeline-onnx"
    assert info["source_hf_repo"] == "primeline/parakeet-primeline"
    assert info["supported_quantizations"] == ["int8", "fp32"]
    assert info["load_from_archive"] is True
    assert info["archive_quantizations"] == ["fp32"]
    assert info["load_from_snapshot_quantizations"] == ["int8"]
    assert info["archive"] == "parakeet-primeline-onnx-v1.zip"
    assert info["manifest"] == "parakeet-primeline-onnx-v1.manifest.json"
    assert info["sha256"] == "a75a87c815f8cd6cb66de1d9462db6b719b97070e6e6a5716408bf4b5c1c46aa"
    assert "mel_fbanks_nemo128.bin" in info["archive_common_files"]


def test_primeline_download_patterns_fetch_deskscribe_archive_package():
    assert onnx_stt._build_allow_patterns("parakeet-primeline", "fp32") == [
        "parakeet-primeline-onnx-v1.zip",
        "parakeet-primeline-onnx-v1.manifest.json",
        "parakeet-primeline-onnx-v1.zip.sha256",
    ]


def test_primeline_int8_download_patterns_fetch_buttermilk_files():
    assert onnx_stt._resolve_repo_id("parakeet-primeline", "int8") == "Buttermilk03/parakeet-primeline-onnx"

    int8_patterns = onnx_stt._build_allow_patterns("parakeet-primeline", "int8")
    assert "config.json" in int8_patterns
    assert "vocab.txt" in int8_patterns
    assert "encoder-model*int8*.onnx" in int8_patterns
    assert "decoder_joint-model*int8*.onnx" in int8_patterns


def test_snapshot_validation_requires_every_nonempty_model_artifact(tmp_path):
    patterns = onnx_stt._build_allow_patterns("parakeet-primeline", "int8")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    (tmp_path / "vocab.txt").write_text("token", encoding="utf-8")
    (tmp_path / "encoder-model-int8.onnx").write_bytes(b"encoder")

    assert onnx_stt._snapshot_has_required_files(tmp_path, patterns) is False

    (tmp_path / "decoder_joint-model-int8.onnx").write_bytes(b"decoder")
    assert onnx_stt._snapshot_has_required_files(tmp_path, patterns) is True


def test_fixed_snapshot_names_do_not_traverse_the_model_tree(monkeypatch, tmp_path):
    patterns = onnx_stt._build_allow_patterns("nemo-canary-1b-v2", "fp32")
    for filename in patterns:
        (tmp_path / filename).write_bytes(b"fixture")

    def unexpected_walk(*args):
        raise AssertionError("fixed filenames do not need a recursive walk")

    monkeypatch.setattr(type(tmp_path), "rglob", unexpected_walk)
    assert onnx_stt._snapshot_has_required_files(tmp_path, patterns)
    (tmp_path / patterns[-1]).write_bytes(b"")
    assert not onnx_stt._snapshot_has_required_files(tmp_path, patterns)


@pytest.mark.parametrize("width", [1, 2, 3, 4])
def test_decode_wav_preserves_sample_width_stereo_mix_and_rate(width):
    data = io.BytesIO()
    scale = 1 << (width * 8 - 1)
    channel_values = [-scale, 0, scale // 2, scale // 2, scale - 1, scale - 1]
    with wave.open(data, "wb") as target:
        target.setparams((2, width, 24000, 0, "NONE", "not compressed"))
        target.writeframes(
            b"".join(
                (v + (128 if width == 1 else 0)).to_bytes(width, "little", signed=width != 1) for v in channel_values
            )
        )
    samples, rate = onnx_stt._audio_bytes_to_float32(data.getvalue(), 16000)
    assert samples.dtype == np.float32 and rate == 24000
    np.testing.assert_array_equal(samples, np.array([-0.5, 0.5, (scale - 1) / scale], dtype=np.float32))


@pytest.mark.parametrize("width", [4, 8])
@pytest.mark.asyncio
async def test_float_wav_reaches_local_models_as_normalized_audio(tmp_path, monkeypatch, width):
    path = tmp_path / "float.wav"
    audio = np.array([[-0.75, 0.25], [0.125, 0.375], [1.25, 1.25]], dtype=f"<f{width}")
    with wave.open(str(path), "wb") as writer:
        writer.setparams((2, width, 24000, 0, "NONE", "not compressed", wave.WAVE_FORMAT_IEEE_FLOAT))
        writer.writeframes(audio.tobytes())

    def check(samples, rate):
        assert samples.dtype == np.float32 and rate == 24000
        np.testing.assert_array_equal(samples, [-0.25, 0.25, 1.0])

    check(*onnx_stt._audio_bytes_to_float32(path.read_bytes(), 16000))
    check(*next(cohere_transcribe._audio_blocks(path, 16000)))

    class Model:
        def recognize(self, samples, *, sample_rate, **_kwargs):
            check(samples, sample_rate)
            return "OK"

    monkeypatch.setattr(onnx_stt, "load_model", lambda *_args: Model())
    assert await onnx_stt.transcribe_audio(path, "nemo-canary-1b-v2") == "OK"


def test_invalid_float_wav_never_reaches_inference():
    data = io.BytesIO()
    with wave.open(data, "wb") as writer:
        writer.setparams((1, 4, 16000, 0, "NONE", "not compressed", wave.WAVE_FORMAT_IEEE_FLOAT))
        writer.writeframes(np.array([np.nan, np.inf], dtype="<f4").tobytes())
    with pytest.raises(ValueError, match="Non-finite"):
        onnx_stt._audio_bytes_to_float32(data.getvalue(), 16000)


def test_raw_stereo_is_mixed_down_before_recognition():
    samples, rate = onnx_stt._audio_bytes_to_float32(
        np.array([16384, -16384, -32768, 0], dtype=np.int16).tobytes(), 16000, channels=2
    )
    assert rate == 16000
    np.testing.assert_array_equal(samples, np.array([0, -0.5], dtype=np.float32))


def test_primeline_load_uses_uploaded_snapshot(monkeypatch, tmp_path):
    calls = {}

    class FakeOnnxAsr:
        @staticmethod
        def load_model(model, path=None, quantization=None):
            calls["model"] = model
            calls["path"] = path
            calls["quantization"] = quantization
            return object()

    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: FakeOnnxAsr)
    monkeypatch.setattr(onnx_stt, "_archive_model_path", lambda model, quantization: tmp_path)
    onnx_stt.unload_model()

    onnx_stt.load_model("parakeet-primeline", quantization="fp32", use_vad=False)

    assert calls == {
        "model": "geier/deskscribe-parakeet-primeline-onnx",
        "path": tmp_path,
        "quantization": None,
    }


def test_primeline_rejects_unpublished_quantization(monkeypatch):
    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: None)
    onnx_stt.unload_model()

    with pytest.raises(ValueError, match="Quantization not supported"):
        onnx_stt.load_model("parakeet-primeline", quantization="fp16", use_vad=False)


def test_primeline_int8_load_uses_buttermilk_snapshot(monkeypatch, tmp_path):
    calls = {}

    class FakeOnnxAsr:
        @staticmethod
        def load_model(model, path=None, quantization=None):
            calls["model"] = model
            calls["path"] = path
            calls["quantization"] = quantization
            return object()

    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: FakeOnnxAsr)
    monkeypatch.setattr(onnx_stt, "_snapshot_model_path", lambda model, quantization: tmp_path)
    onnx_stt.unload_model()

    onnx_stt.load_model("parakeet-primeline", quantization="int8", use_vad=False)

    assert calls == {
        "model": "Buttermilk03/parakeet-primeline-onnx",
        "path": tmp_path,
        "quantization": "int8",
    }


def test_concurrent_model_loads_reuse_one_session(monkeypatch):
    calls = 0

    class FakeOnnxAsr:
        @staticmethod
        def load_model(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            threading.Event().wait(0.05)
            return object()

    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: FakeOnnxAsr)
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: None)
    onnx_stt.unload_model()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            onnx_stt.load_model,
            "nemo-canary-1b-v2",
            "int8",
            False,
        )
        second = executor.submit(
            onnx_stt.load_model,
            "nemo-canary-1b-v2",
            "int8",
            False,
        )
        first_model = first.result(timeout=1)
        second_model = second.result(timeout=1)

    assert first_model is second_model
    assert calls == 1
    onnx_stt.unload_model()


@pytest.mark.asyncio
async def test_preload_loads_a_downloaded_model_that_transcription_reuses(monkeypatch):
    loads = 0

    class FakeModel:
        @staticmethod
        def recognize(_audio, **_kwargs):
            return "hallo welt"

    class FakeOnnxAsr:
        @staticmethod
        def load_model(*_args, **_kwargs):
            nonlocal loads
            loads += 1
            return FakeModel()

    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: FakeOnnxAsr)
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: None)
    monkeypatch.setattr(onnx_stt, "is_model_downloaded", lambda *_args: True)
    onnx_stt.unload_model()

    assert await onnx_stt.start_model_preload("nemo-canary-1b-v2", "int8") is True
    text = await onnx_stt.transcribe_audio_bytes(
        bytes(3200),
        model_name="nemo-canary-1b-v2",
        quantization="int8",
        use_vad=False,
    )

    assert text == "hallo welt"
    assert loads == 1
    monkeypatch.setattr(
        onnx_stt, "is_model_downloaded", lambda *_args: pytest.fail("a warm session requires no cache scan")
    )
    assert await onnx_stt.start_model_preload("nemo-canary-1b-v2", "int8") is True
    assert loads == 1
    onnx_stt.unload_model()


@pytest.mark.asyncio
async def test_preload_never_downloads_a_missing_model(monkeypatch):
    def unexpected_load(*_args, **_kwargs):
        raise AssertionError("a preload must not download or load a missing model")

    monkeypatch.setattr(onnx_stt, "load_model", unexpected_load)
    monkeypatch.setattr(onnx_stt, "is_model_downloaded", lambda *_args: False)

    assert await onnx_stt.start_model_preload("nemo-canary-1b-v2", "int8") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [True, False])
async def test_download_progress_is_scoped_to_one_transfer_even_when_the_ui_closes(monkeypatch, tmp_path, metadata):
    import huggingface_hub as hub
    from huggingface_hub.utils import LocalEntryNotFoundError
    from huggingface_hub.utils.tqdm import tqdm as original_progress

    model = "nemo-canary-1b-v2"
    filenames = ["config.json", "vocab.txt", "encoder-model.int8.onnx", "decoder-model.int8.onnx"]
    for filename in filenames:
        (tmp_path / filename).write_bytes(b"fixture")
    progress = []
    downloaded = []

    def on_progress(value, message):
        progress.append((value, message))
        if 0 < value < 100:
            raise RuntimeError("UI closed")

    def snapshot(*, repo_id, cache_dir, allow_patterns, tqdm_class):
        assert cache_dir == tmp_path
        assert list(tqdm_class(range(4), total=4)) == list(range(4))
        return str(tmp_path)

    def download(*, repo_id, filename, cache_dir, local_files_only=False, tqdm_class=None):
        from huggingface_hub.utils.tqdm import tqdm

        assert tqdm is original_progress
        if local_files_only and filename != filenames[0]:
            raise LocalEntryNotFoundError("missing")
        if not local_files_only:
            downloaded.append(filename)
            with tqdm_class(total=7, initial=2, unit="B") as counter:
                counter.update(5)
        return str(tmp_path / filename)

    files = [{"filename": name, "size": 7} for name in filenames] if metadata else []
    monkeypatch.setattr(onnx_stt, "_download_state", {})
    monkeypatch.setattr(onnx_stt, "is_model_downloaded", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(onnx_stt, "_list_repo_files", lambda *_args: files)
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(hub, "snapshot_download", snapshot)
    monkeypatch.setattr(hub, "hf_hub_download", download)
    assert await onnx_stt.download_model(model, "int8", on_progress=on_progress)
    assert downloaded == (filenames[1:] if metadata else [])
    assert [value for value, _ in progress] == sorted(value for value, _ in progress)
    assert any(value == 50.0 for value, _ in progress)
    assert progress[-1] == (100.0, "Download complete!")
    assert onnx_stt.get_download_state(model, "int8")["status"] == "ready"


@pytest.mark.parametrize("metadata", [True, False])
def test_model_transfer_uses_hub_cache_and_progress_without_network(tmp_path, monkeypatch, metadata):
    from functools import partial
    from importlib import import_module

    import huggingface_hub as hub
    from huggingface_hub.utils import get_session

    # Exercise the actual transport from either release or development Hub.
    httpx = import_module(type(get_session()).__module__.split(".")[0])
    for name in ("hf_hub_download", "snapshot_download"):
        monkeypatch.setattr(hub, name, partial(getattr(hub, name), endpoint="http://127.0.0.1:1", token=False))

    body = b'{"version":"example"}'
    files = [{"filename": "config.json", "size": len(body)}] if metadata else []
    repo = "scriber-fixtures/tiny-model"
    received = []
    calls = []

    def send(self, request, **kwargs):
        path = request.url.path
        calls.append((request.method, path))
        if "/resolve/" in path:
            headers = {
                "Content-Length": str(len(body)),
                "ETag": '"' + "2" * 64 + '"',
                "X-Repo-Commit": "1" * 40,
                "Accept-Ranges": "bytes",
            }
            return httpx.Response(
                200, headers=headers, content=b"" if request.method == "HEAD" else body, request=request
            )
        assert path.startswith("/api/models/" + repo)
        payload = (
            [{"type": "file", "path": "config.json", "size": len(body), "oid": "2" * 40}]
            if "/tree/" in path
            else {
                "id": repo,
                "modelId": repo,
                "sha": "1" * 40,
                "siblings": [{"rfilename": "config.json", "size": len(body)}],
            }
        )
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(onnx_stt, "_candidate_cache_dirs", lambda: [tmp_path])
    monkeypatch.setattr(onnx_stt, "_list_repo_files", lambda *_args: files)
    onnx_stt._download_model_files(
        repo, tmp_path, ["config.json"], lambda percent, msg: received.append((percent, msg))
    )
    assert any(method == "GET" and "/resolve/" in url for method, url in calls)
    assert received and received[-1][0] == 99.9
    calls.clear()
    local = onnx_stt._cached_snapshot(repo, ["config.json"])
    assert (local / "config.json").read_bytes() == body
    assert not calls


def test_installed_primeline_snapshot_is_opened_locally(monkeypatch, tmp_path):
    import huggingface_hub as hub

    for name in ("config.json", "vocab.txt", "encoder-model.int8.onnx", "decoder_joint-model.int8.onnx"):
        (tmp_path / name).write_bytes(b"data")

    def snapshot(**kwargs):
        assert kwargs["local_files_only"] is True
        return str(tmp_path)

    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(hub, "snapshot_download", snapshot)
    assert onnx_stt._snapshot_model_path("parakeet-primeline", "int8") == tmp_path


def test_model_cache_normalizes_fp32_aliases(monkeypatch):
    calls = 0

    class FakeOnnxAsr:
        @staticmethod
        def load_model(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            return object()

    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: FakeOnnxAsr)
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: None)
    onnx_stt.unload_model()

    fp32_model = onnx_stt.load_model("nemo-canary-1b-v2", "fp32", False)
    alias_model = onnx_stt.load_model("nemo-canary-1b-v2", "full", False)

    assert fp32_model is alias_model
    assert calls == 1
    onnx_stt.unload_model()


def test_model_cache_releases_previous_model_after_successful_switch(monkeypatch):
    loaded_models = []

    class FakeOnnxAsr:
        @staticmethod
        def load_model(*_args, **_kwargs):
            model = object()
            loaded_models.append(model)
            return model

    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: FakeOnnxAsr)
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: None)
    onnx_stt.unload_model()

    first = onnx_stt.load_model("nemo-canary-1b-v2", "int8", False)
    second = onnx_stt.load_model("nemo-canary-1b-v2", "fp32", False)

    assert first is loaded_models[0]
    assert second is loaded_models[1]
    assert list(onnx_stt._model_cache.values()) == [second]
    assert list(onnx_stt._model_cache) == ["nemo-canary-1b-v2_fp32_False"]
    onnx_stt.unload_model()


def test_load_model_rejects_unknown_model_before_runtime_import(monkeypatch):
    monkeypatch.setattr(
        onnx_stt,
        "_get_onnx_asr",
        lambda: pytest.fail("runtime imported for unknown model"),
    )

    with pytest.raises(ValueError, match="Unknown ONNX model"):
        onnx_stt.load_model("arbitrary/remote-model", "int8", False)


@pytest.mark.asyncio
async def test_transcribe_audio_bytes_loads_model_off_event_loop(monkeypatch):
    event_loop_thread = threading.get_ident()
    load_thread = None

    class FakeModel:
        @staticmethod
        def recognize(*_args, **_kwargs):
            return "complete transcript"

    def _load_model(*_args, **_kwargs):
        nonlocal load_thread
        load_thread = threading.get_ident()
        return FakeModel()

    monkeypatch.setattr(onnx_stt, "load_model", _load_model)

    text = await onnx_stt.transcribe_audio_bytes(
        b"\0\0" * 160,
        model_name="nemo-canary-1b-v2",
        use_vad=False,
    )

    assert text == "complete transcript"
    assert load_thread is not None
    assert load_thread != event_loop_thread


@pytest.mark.asyncio
async def test_transcribe_audio_does_not_split_string_vad_result(monkeypatch, tmp_path):
    class FakeModel:
        @staticmethod
        def recognize(*_args, **_kwargs):
            return "whole result"

    monkeypatch.setattr(onnx_stt, "load_model", lambda *_args, **_kwargs: FakeModel())

    audio_path = tmp_path / "audio.wav"
    with wave.open(str(audio_path), "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(bytes(8))

    text = await onnx_stt.transcribe_audio(
        str(audio_path),
        model_name="nemo-canary-1b-v2",
        use_vad=True,
    )

    assert text == "whole result"


@pytest.mark.asyncio
async def test_transcribe_audio_normalizes_non_wav_and_removes_temporary_file(
    monkeypatch,
    tmp_path,
):
    source_path = tmp_path / "audio.mp3"
    source_path.write_bytes(b"ID3 synthetic")
    prepared_path = tmp_path / "prepared.wav"
    with wave.open(str(prepared_path), "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(np.array([16384, -8192], dtype="<i2").tobytes())

    class FakeModel:
        @staticmethod
        def recognize(audio, *, sample_rate, **_kwargs):
            np.testing.assert_array_equal(audio, [0.5, -0.25])
            assert sample_rate == 16000
            assert prepared_path.exists()
            return "normalized result"

    async def _prepare(_path):
        return prepared_path, prepared_path

    monkeypatch.setattr(onnx_stt, "_prepare_onnx_audio_path", _prepare)
    monkeypatch.setattr(onnx_stt, "load_model", lambda *_args, **_kwargs: FakeModel())

    text = await onnx_stt.transcribe_audio(
        str(source_path),
        model_name="nemo-canary-1b-v2",
        use_vad=True,
    )

    assert text == "normalized result"
    assert prepared_path.exists() is False


def test_primeline_archive_download_status_requires_extracted_files(monkeypatch, tmp_path):
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: tmp_path)
    assert onnx_stt.is_model_downloaded("parakeet-primeline", quantization="fp32") is False

    extract_dir = onnx_stt._archive_extract_dir("parakeet-primeline", "fp32")
    extract_dir.mkdir(parents=True)
    for filename in onnx_stt._archive_required_files("parakeet-primeline", "fp32"):
        (extract_dir / filename).write_text("test", encoding="utf-8")

    assert onnx_stt.is_model_downloaded("parakeet-primeline", quantization="fp32") is True


def _install_archive_fixture(monkeypatch, tmp_path, *, sidecar_sha: str | None = None):
    info = dict(onnx_stt.ONNX_MODELS["parakeet-primeline"])
    required = onnx_stt._archive_required_files("parakeet-primeline", "fp32")
    archive_path = tmp_path / info["archive"]
    with zipfile.ZipFile(archive_path, "w") as archive:
        for filename in required:
            archive.writestr(filename, f"fixture:{filename}")
    archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    info["sha256"] = archive_sha
    monkeypatch.setitem(onnx_stt.ONNX_MODELS, "parakeet-primeline", info)

    manifest_path = tmp_path / info["manifest"]
    manifest_path.write_text(
        json.dumps(
            {
                "archive": info["archive"],
                "sha256": archive_sha,
                "size": archive_path.stat().st_size,
                "required_files": required,
            }
        ),
        encoding="utf-8",
    )
    sha_path = tmp_path / info["sha256_file"]
    sha_path.write_text(
        f"{sidecar_sha or archive_sha}  {info['archive']}\n",
        encoding="utf-8",
    )
    files = {
        info["archive"]: archive_path,
        info["manifest"]: manifest_path,
        info["sha256_file"]: sha_path,
    }
    hub = types.ModuleType("huggingface_hub")
    hub.hf_hub_download = lambda **kwargs: str(files[kwargs["filename"]])
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: tmp_path / "cache")
    return required


def test_archive_model_path_verifies_manifest_sidecar_and_payload(monkeypatch, tmp_path):
    required = _install_archive_fixture(monkeypatch, tmp_path)

    extracted = onnx_stt._archive_model_path("parakeet-primeline", "fp32")

    assert all((extracted / filename).is_file() for filename in required)


def test_archive_model_path_rejects_conflicting_sha_sidecar(monkeypatch, tmp_path):
    _install_archive_fixture(monkeypatch, tmp_path, sidecar_sha="0" * 64)

    with pytest.raises(ValueError, match="Conflicting SHA-256 metadata"):
        onnx_stt._archive_model_path("parakeet-primeline", "fp32")


@pytest.mark.asyncio
async def test_download_rechecks_cache_after_acquiring_worker_lock(monkeypatch):
    cache_checks = iter([False, True])
    progress = []
    monkeypatch.setattr(
        onnx_stt,
        "is_model_downloaded",
        lambda *_args, **_kwargs: next(cache_checks),
    )

    result = await onnx_stt.download_model(
        "parakeet-primeline",
        quantization="int8",
        on_progress=lambda value, message: progress.append((value, message)),
    )

    assert result is True
    assert progress == [
        (0.0, "Downloading model files (int8). This can take a while..."),
        (100.0, "Already downloaded"),
    ]


@pytest.mark.asyncio
async def test_concurrent_download_requests_claim_model_once(monkeypatch):
    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()

    preflight_barrier = threading.Barrier(2)
    worker_check_started = threading.Event()
    release_worker = threading.Event()
    call_lock = threading.Lock()
    calls = 0

    def _downloaded(*_args, **_kwargs):
        nonlocal calls
        with call_lock:
            calls += 1
            call_number = calls
        if call_number <= 2:
            preflight_barrier.wait(timeout=2)
            return False
        worker_check_started.set()
        assert release_worker.wait(timeout=2)
        return True

    monkeypatch.setattr(onnx_stt, "is_model_downloaded", _downloaded)

    first = asyncio.create_task(onnx_stt.download_model("parakeet-primeline", "int8"))
    second = asyncio.create_task(onnx_stt.download_model("parakeet-primeline", "int8"))
    assert await asyncio.to_thread(worker_check_started.wait, 1)
    await asyncio.sleep(0)
    release_worker.set()
    results = await asyncio.gather(first, second)

    assert sorted(results) == [False, True]
    assert calls == 3

    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()


@pytest.mark.asyncio
async def test_progress_callback_failure_does_not_abort_download(monkeypatch):
    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()
    cache_checks = iter([False, True])
    monkeypatch.setattr(
        onnx_stt,
        "is_model_downloaded",
        lambda *_args, **_kwargs: next(cache_checks),
    )

    result = await onnx_stt.download_model(
        "parakeet-primeline",
        "int8",
        on_progress=lambda *_args: (_ for _ in ()).throw(RuntimeError("UI closed")),
    )

    assert result is True
    assert onnx_stt.get_download_state("parakeet-primeline", "int8")["status"] == "ready"
    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()


@pytest.mark.asyncio
async def test_cancelled_http_waiter_does_not_cancel_download_worker(monkeypatch):
    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()
    worker_started = threading.Event()
    release_worker = threading.Event()
    calls = 0

    def _downloaded(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        worker_started.set()
        assert release_worker.wait(timeout=2)
        return True

    monkeypatch.setattr(onnx_stt, "is_model_downloaded", _downloaded)

    task = asyncio.create_task(onnx_stt.download_model("parakeet-primeline", "int8"))
    assert await asyncio.to_thread(worker_started.wait, 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    release_worker.set()
    for _ in range(100):
        if onnx_stt.get_download_state("parakeet-primeline", "int8").get("status") == "ready":
            break
        await asyncio.sleep(0.01)

    assert onnx_stt.get_download_state("parakeet-primeline", "int8")["status"] == "ready"
    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()


def test_delete_model_refuses_active_download(monkeypatch):
    monkeypatch.setattr(onnx_stt, "is_model_downloading", lambda _model: True)
    monkeypatch.setattr(
        onnx_stt,
        "unload_model",
        lambda *_args, **_kwargs: pytest.fail("active model was unloaded"),
    )

    assert onnx_stt.delete_model("parakeet-primeline", quantization="int8") is False


def test_download_status_is_isolated_by_quantization(monkeypatch):
    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()
    monkeypatch.setattr(onnx_stt, "is_model_downloaded", lambda *_args, **_kwargs: False)

    onnx_stt._set_download_state(
        "parakeet-primeline",
        "error",
        -1.0,
        "fp32 failed",
        quantization="fp32",
    )
    onnx_stt._set_download_state(
        "parakeet-primeline",
        "downloading",
        42.0,
        "int8 active",
        quantization="int8",
    )

    assert onnx_stt.get_model_status("parakeet-primeline", "fp32")["status"] == "error"
    int8_status = onnx_stt.get_model_status("parakeet-primeline", "int8")
    assert int8_status["status"] == "downloading"
    assert int8_status["progress"] == 42.0
    assert onnx_stt.is_model_downloading("parakeet-primeline") is True
    assert onnx_stt.is_model_downloading("parakeet-primeline", "fp32") is False

    with onnx_stt._download_state_lock:
        onnx_stt._download_state.clear()


def test_delete_model_rejects_unsupported_quantization_before_unload(monkeypatch):
    monkeypatch.setattr(
        onnx_stt,
        "unload_model",
        lambda *_args, **_kwargs: pytest.fail("invalid selection unloaded the active model"),
    )

    with pytest.raises(ValueError, match="Quantization not supported"):
        onnx_stt.delete_model("parakeet-primeline", quantization="fp16")
