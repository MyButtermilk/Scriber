"""Cohere uses the regular ONNX lifecycle, but never downloads during recognition."""

import asyncio
import hashlib
import os
import threading
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import huggingface_hub
import pytest

from src import cohere_model as cohere, onnx_stt
from src.core.error_taxonomy import ErrorCategory
from src.core.provider_errors import provider_user_error

MODEL = cohere.MODEL_ID
ASSETS = {"tokenizer.json": b"vocab", "onnx/encoder_q4.onnx": b"first", "onnx/decoder_q4.onnx": b"second"}


@pytest.fixture
def model_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(onnx_stt, "_model_cache", {})
    monkeypatch.setattr(onnx_stt, "_download_state", {})
    monkeypatch.setattr(onnx_stt, "_list_repo_files", lambda *_: pytest.fail("unversioned repository query"))
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **_: pytest.fail("unscoped download"))
    monkeypatch.setattr(
        cohere, "FILES", {name: (len(data), hashlib.sha256(data).hexdigest()) for name, data in ASSETS.items()}
    )
    root = cohere.directory(tmp_path)

    def transfer(*, repo_id, filename, local_dir, token, revision, force_download, tqdm_class):
        assert local_dir == root and filename in ASSETS
        assert repo_id == cohere.REPO and token is False and revision == cohere.REVISION
        path = root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        assert force_download == path.exists()
        with tqdm_class(total=len(ASSETS[filename]), unit="B") as progress:
            path.write_bytes(ASSETS[filename])
            progress.update(path.stat().st_size)
        return str(path)

    hub = Mock(side_effect=transfer)
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", hub)
    return root, hub


def test_idle_release_waits_for_both_pipelines_and_preserves_a_replacement(monkeypatch):
    key = onnx_stt._session_key(MODEL, "q4", False)
    cache = {key: object(), "parakeet-primeline_int8_False": object()}
    monkeypatch.setattr(onnx_stt, "_model_cache", cache)
    submitted = Mock()
    monkeypatch.setattr(onnx_stt, "_executor", submitted)
    with onnx_stt.model_session(MODEL):
        with onnx_stt.model_session(MODEL):
            onnx_stt.release_idle_model(MODEL)
            onnx_stt.release_idle_model(MODEL)
        submitted.submit.assert_not_called()
    submitted.submit.assert_called_once_with(onnx_stt._evict_if_idle, MODEL)
    # A new command arrived between scheduling eviction and worker execution.
    with onnx_stt.model_session(MODEL):
        assert not onnx_stt._evict_if_idle(MODEL)
        assert key in cache
    assert onnx_stt._evict_if_idle(MODEL)
    assert list(cache) == ["parakeet-primeline_int8_False"]
    assert not onnx_stt._evict_if_idle(MODEL)


def test_reselecting_cohere_before_the_last_track_finishes_keeps_the_session(monkeypatch):
    from src.config import Config
    from src.meeting_finalizer import MeetingFinalizer

    monkeypatch.setattr(Config, "DEFAULT_STT_SERVICE", "onnx_local")
    monkeypatch.setattr(Config, "ONNX_MODEL", MODEL)
    with onnx_stt.model_session(MODEL):
        onnx_stt.release_idle_model(MODEL)
        assert MODEL in onnx_stt._release_on_idle
        MeetingFinalizer._release_meeting_cohere()
        assert MODEL not in onnx_stt._release_on_idle


def test_second_model_does_not_displace_an_active_meeting_session(monkeypatch):
    cache = {}
    open_model = Mock(side_effect=lambda *_: object())
    executor = Mock()
    executor.submit.side_effect = lambda operation, *args: operation(*args)
    monkeypatch.setattr(onnx_stt, "_model_cache", cache)
    monkeypatch.setattr(onnx_stt, "_executor", executor)
    monkeypatch.setattr(onnx_stt, "_open_recognizer", open_model)
    with onnx_stt.model_session(MODEL):
        microphone = onnx_stt.load_model(MODEL, "q4", False)
        with onnx_stt.model_session(onnx_stt.DEFAULT_MODEL):
            dictation = onnx_stt.load_model(onnx_stt.DEFAULT_MODEL, "fp32", False)
        assert onnx_stt.load_model(MODEL, "q4", False) is microphone
        assert open_model.call_count == 2
    assert list(cache.values()) == [dictation]
    assert MODEL not in onnx_stt._release_on_idle


@pytest.mark.asyncio
async def test_last_session_waits_for_its_worker_but_not_for_another_user(monkeypatch):
    eviction = Future()
    executor = Mock()
    executor.submit.return_value = eviction
    monkeypatch.setattr(onnx_stt, "_executor", executor)
    with onnx_stt.model_session(MODEL) as last:
        with onnx_stt.model_session(MODEL) as shared:
            onnx_stt.release_idle_model(MODEL)
        await shared.wait_for_eviction()
        executor.submit.assert_not_called()
    waiter = asyncio.create_task(last.wait_for_eviction())
    await asyncio.sleep(0)
    assert not waiter.done()
    executor.submit.assert_called_once_with(onnx_stt._evict_if_idle, MODEL)
    onnx_stt.keep_model_warm(MODEL)
    eviction.set_result(onnx_stt._evict_if_idle(MODEL))
    await waiter
    assert not eviction.result()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["preload", "load", "recognize"])
async def test_cancelled_waiter_reserves_model_until_worker_finishes(monkeypatch, operation):
    started = threading.Event()
    proceed = threading.Event()
    evicted = threading.Event()
    key = onnx_stt._session_key(MODEL, "q4", False)
    cache = {}
    monkeypatch.setattr(onnx_stt, "_model_cache", cache)
    evict = onnx_stt._evict_if_idle

    def block_worker(*_args, **_kwargs):
        started.set()
        assert proceed.wait(5)
        return "done"

    def load(*_args):
        if operation != "recognize":
            block_worker()
        cache[key] = Mock(recognize=block_worker)
        return cache[key]

    def observe(name):
        if evict(name):
            evicted.set()

    monkeypatch.setattr(onnx_stt, "_preload_downloaded_model", load)
    monkeypatch.setattr(onnx_stt, "load_model", load)
    monkeypatch.setattr(onnx_stt, "_evict_if_idle", observe)
    if operation == "preload":
        future = onnx_stt.start_model_preload(MODEL)
    else:
        future = asyncio.create_task(onnx_stt.transcribe_audio_bytes(bytes(1024), model_name=MODEL))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        future.cancel()
        with pytest.raises(asyncio.CancelledError):
            await future
        onnx_stt.release_idle_model(MODEL)
        assert onnx_stt._model_users[MODEL]
        with pytest.raises(onnx_stt.ModelBusyError), onnx_stt.model_session(MODEL, removing=True):
            pytest.fail("A worker is still using the model")
    finally:
        proceed.set()
    assert await asyncio.to_thread(evicted.wait, 5)
    assert not cache and not onnx_stt._model_users[MODEL]


@pytest.mark.asyncio
async def test_cancelled_load_queued_behind_a_preload_retires_the_shared_model(monkeypatch):
    busy = threading.Event()
    proceed = threading.Event()
    retired = threading.Event()
    evict = onnx_stt._evict_if_idle
    open_model = Mock(return_value=object())

    def installed(*_args):
        busy.set()
        assert proceed.wait(5)
        return True

    def observe(name):
        if evict(name):
            retired.set()

    monkeypatch.setattr(onnx_stt, "_model_cache", {})
    monkeypatch.setattr(onnx_stt, "_open_recognizer", open_model)
    monkeypatch.setattr(onnx_stt, "_evict_if_idle", observe)
    monkeypatch.setattr(onnx_stt, "is_model_downloaded", installed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(onnx_stt, "_executor", pool)
        preload = onnx_stt.start_model_preload(MODEL)
        try:
            assert await asyncio.to_thread(busy.wait, 5)
            task = asyncio.create_task(onnx_stt.transcribe_audio_bytes(bytes(1024), model_name=MODEL))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            onnx_stt.release_idle_model(MODEL)
            assert onnx_stt._model_users[MODEL] == 2
        finally:
            proceed.set()
        assert await preload
        assert await asyncio.to_thread(retired.wait, 5)
    open_model.assert_called_once()
    assert not onnx_stt._model_cache and not onnx_stt._model_users[MODEL]


@pytest.mark.asyncio
async def test_rejected_load_releases_reservation(monkeypatch):
    executor = Mock()
    executor.submit.side_effect = RuntimeError("executor shut down")
    monkeypatch.setattr(onnx_stt, "_executor", executor)
    with pytest.raises(RuntimeError, match="shut down"):
        await onnx_stt.transcribe_audio_bytes(bytes(1024), model_name=MODEL)
    assert not onnx_stt._model_users[MODEL]


def test_catalog_is_pinned_data_only_and_reports_the_size_of_the_required_files():
    info = onnx_stt.get_model_info(MODEL)
    assert info and info["runtime"] == "onnxruntime" and info["supports_language_param"]
    assert info["supported_quantizations"] == ["q4"] and not info["supports_timestamps"]
    assert "de" in info["languages"] and len(info["languages"]) == 14
    assert len(bytes.fromhex(cohere.REVISION)) == 20
    assert set(onnx_stt._build_allow_patterns(MODEL, "q4")) == set(cohere.FILES)
    assert sum(size for size, _ in cohere.FILES.values()) == 1_419_328_103
    assert all(len(bytes.fromhex(digest)) == 32 for _, digest in cohere.FILES.values())
    assert {name for name in cohere.FILES if not name.endswith(".json")} == {
        "LICENSE",
        "onnx/encoder_q4.onnx",
        "onnx/decoder_q4.onnx",
    }
    assert onnx_stt.DEFAULT_MODEL == "nemo-parakeet-tdt-0.6b-v3"


@pytest.mark.asyncio
async def test_download_progress_and_verification_precede_ready_and_do_not_run_during_polling(model_cache, monkeypatch):
    root, hub = model_cache
    events = []
    assert await onnx_stt.download_model(MODEL, on_progress=lambda pct, text: events.append((pct, text)))
    assert hub.call_count == len(ASSETS)
    assert [p for p, _ in events] == sorted(p for p, _ in events)
    assert events[-2:] == [(99.9, "Verifying model files..."), (100.0, "Download complete!")]
    assert cohere.installed(root)
    monkeypatch.setattr(cohere, "matches", lambda *_: pytest.fail("hashing the full model during polling"))
    monkeypatch.setattr(onnx_stt, "_cached_snapshot", lambda *_: None)
    for selected in ("int8", "fp32", "q4"):
        listing = onnx_stt.list_available_models(selected)
        assert [item["id"] for item in listing if item["downloaded"]] == [MODEL]
    assert not onnx_stt.is_model_downloaded(MODEL, "int8")
    assert await onnx_stt.download_model(MODEL)
    assert hub.call_count == len(ASSETS)


@pytest.mark.asyncio
async def test_no_implicit_download_or_unverified_load_even_if_a_model_is_preloaded(model_cache, monkeypatch):
    root, hub = model_cache
    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: pytest.fail("unrelated ASR or VAD download"))
    with pytest.raises(ValueError, match="not supported"):
        await onnx_stt.download_model(MODEL, "int8")
    with pytest.raises(ValueError, match="not supported"):
        onnx_stt.load_model(MODEL, "fp32")
    assert not await onnx_stt.start_model_preload(MODEL)
    with pytest.raises(FileNotFoundError, match="Download Cohere"):
        await onnx_stt.transcribe_audio_bytes(b"\0\0", model_name=MODEL)
    hub.assert_not_called()
    assert await onnx_stt.download_model(MODEL)
    changed = root / "onnx/encoder_q4.onnx"
    original = changed.stat()
    changed.write_bytes(b"other")
    os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert cohere.installed(root)  # A cheap status fingerprint is not a trusted signature.
    with pytest.raises(ValueError, match="verification failed"):
        onnx_stt.load_model(MODEL)
    assert not cohere.installed(root)
    hub.reset_mock()
    assert await onnx_stt.download_model(MODEL)
    hub.assert_called_once()
    assert hub.call_args.kwargs["filename"] == "onnx/encoder_q4.onnx"
    assert hub.call_args.kwargs["force_download"]
    assert cohere.installed(root)


@pytest.mark.asyncio
async def test_locked_weight_does_not_expose_a_private_cache_path(model_cache, monkeypatch):
    assert await onnx_stt.download_model(MODEL)
    monkeypatch.setattr(cohere, "matches", Mock(side_effect=PermissionError("private/username/encoder.onnx")))
    with pytest.raises(ValueError) as error:
        onnx_stt.load_model(MODEL)
    assert str(error.value) == cohere.VERIFICATION_ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize("from_file", [True, False])
async def test_cancellation_reaches_worker_and_preserves_input_until_it_returns(monkeypatch, tmp_path, from_file):
    started = asyncio.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    model = Mock()
    temporary = tmp_path / "prepared.wav"
    temporary.touch()
    signals = []

    async def prepare(_path):
        return temporary, temporary

    def recognize(_audio, *, cancelled, **_kwargs):
        loop.call_soon_threadsafe(started.set)
        signals.append((cancelled.wait(5), temporary.exists()))
        loop.call_soon_threadsafe(finished.set)
        return ""

    model.recognize.side_effect = recognize
    monkeypatch.setattr(onnx_stt, "load_model", lambda *_args: model)
    monkeypatch.setattr(onnx_stt, "_prepare_onnx_audio_path", prepare)
    request = (
        onnx_stt.transcribe_audio("ignored", model_name=MODEL)
        if from_file
        else onnx_stt.transcribe_audio_bytes(bytes(16000), model_name=MODEL)
    )
    task = asyncio.create_task(request)
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(finished.wait(), 6)
    assert signals == [(True, True)]
    if from_file:
        async with asyncio.timeout(5):
            while temporary.exists():
                await asyncio.sleep(0.01)
    else:
        assert temporary.exists()


@pytest.mark.asyncio
async def test_partial_download_is_resumable_and_never_exposes_a_signed_url(model_cache):
    root, hub = model_cache
    transfer = hub.side_effect

    def interrupt(**args):
        if args["filename"].startswith("onnx/"):
            raise OSError("https://example.invalid/secret?signature=do-not-log")
        return transfer(**args)

    hub.side_effect = interrupt
    events = []
    assert not await onnx_stt.download_model(MODEL, on_progress=lambda _, text: events.append(text))
    assert not cohere.installed(root)
    assert "secret" not in repr(events) and events[-1] == cohere.DOWNLOAD_ERROR
    assert onnx_stt.get_model_status(MODEL)["message"] == cohere.DOWNLOAD_ERROR
    hub.reset_mock()
    hub.side_effect = transfer
    assert await onnx_stt.download_model(MODEL)
    assert [call.kwargs["filename"] for call in hub.call_args_list] == list(ASSETS)[1:]


@pytest.mark.asyncio
async def test_invalid_remote_contents_never_get_a_marker_or_ready_event(model_cache):
    root, hub = model_cache
    transfer = hub.side_effect

    def corrupt(**args):
        result = transfer(**args)
        if args["filename"] == "tokenizer.json":
            Path(result).write_bytes(b"wrong")
        return result

    hub.side_effect = corrupt
    events = []
    assert not await onnx_stt.download_model(MODEL, on_progress=lambda pct, _: events.append(pct))
    assert max(events) < 100 and not cohere.installed(root)
    assert onnx_stt.get_model_status(MODEL)["message"] == cohere.VERIFICATION_ERROR


@pytest.mark.asyncio
async def test_file_pcm_and_preload_share_one_verified_session_and_delete_only_this_revision(
    model_cache, monkeypatch, tmp_path
):
    from src import cohere_transcribe

    root, hub = model_cache
    assert await onnx_stt.download_model(MODEL)
    hub.reset_mock()
    create = Mock()
    create.return_value.recognize.return_value = "Guten Morgen."
    monkeypatch.setattr(cohere_transcribe, "CohereTranscribe", create)
    monkeypatch.setattr(onnx_stt, "_get_onnx_asr", lambda: pytest.fail("no Silero needed"))
    assert await onnx_stt.start_model_preload(MODEL)
    path = tmp_path / "source.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(b"\1\0" * 8000)
    assert await onnx_stt.transcribe_audio(str(path), MODEL, "de-DE") == "Guten Morgen."
    assert await onnx_stt.transcribe_audio_bytes(path.read_bytes(), model_name=MODEL) == "Guten Morgen."
    create.assert_called_once_with(root, quantization="q4")
    file_call, pcm_call = create.return_value.recognize.call_args_list
    assert file_call.kwargs["language"] == "de-DE"
    assert isinstance(pcm_call.kwargs["cancelled"], threading.Event)
    assert not pcm_call.kwargs["cancelled"].is_set()
    assert pcm_call.kwargs["sample_rate"] == 16000
    assert pcm_call.kwargs["language"] is None
    assert pcm_call.args[0].shape == (8000,)
    hub.assert_not_called()
    sibling = root.with_name("unrelated")
    sibling.mkdir()
    with onnx_stt._download_lock:
        assert not onnx_stt.delete_model(MODEL)
    assert onnx_stt.delete_model(MODEL)
    assert not root.exists() and sibling.exists() and path.exists()
    assert not onnx_stt._model_cache
    assert onnx_stt.get_model_status(MODEL)["status"] == "not_downloaded"
    assert not onnx_stt.delete_model(MODEL)


@pytest.mark.parametrize(
    ("message", "code"),
    [(cohere.MISSING_ERROR, "onnx_model_missing"), (cohere.VERIFICATION_ERROR, "onnx_model_verification_failed")],
)
def test_safe_actionable_local_guidance(message, code):
    error = provider_user_error("onnx_local", RuntimeError(f"onnx_local error: {message}"))
    assert error.code == code and error.message == message
    assert error.category is ErrorCategory.CONFIG_INVALID and not error.retryable
