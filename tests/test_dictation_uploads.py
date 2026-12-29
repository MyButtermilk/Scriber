"""Work of a buffered dictation that must not sit between stop and the text."""

import asyncio
import contextlib
import io
import json
import subprocess
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pipecat.frames.frames import EndFrame, ErrorFrame, InputAudioRawFrame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection

from src import audio_prepare, buffered_stt, cloud_async_stt, openrouter_audio, pipeline as pipeline_module
from src.assemblyai_async_stt import transcribe_with_assemblyai_pre_recorded
from src.audio_prepare import CAPTURE_TIME_MP3, CapturedMp3, prepare_provider_wav_stream
from src.cloud_async_stt import (
    DeepgramAsyncProcessor,
    OpenRouterSTTProcessor,
    SpeechmaticsAsyncProcessor,
    transcribe_with_gemini_audio,
    transcribe_with_speechmatics_batch,
)
from src.config import Config
from src.core.provider_errors import ProviderTransportError
from src.gladia_stt import transcribe_with_gladia_pre_recorded
from src.pipeline import ScriberPipeline, _AnalyzerCache
from src.pipeline_processors import _delete_soniox_resources
from src.runtime import capture_time_encoder, provider_http
from src.runtime.capture_time_encoder import CaptureTimeFfmpegEncoder
from src.runtime.ffmpeg_commands import mp3_capture_args, mp3_transcode_args
from src.runtime.media_tools import find_media_tool
from src.runtime.provider_http import ProviderHttpTransport
from src.runtime.task_supervisor import AsyncTaskSupervisor

_GEMINI_FILE = {"name": "files/x", "uri": "u", "state": "ACTIVE", "mimeType": "audio/mpeg"}
_DELETING_PROVIDERS = {
    "gemini": (transcribe_with_gemini_audio, {"filename": "a.mp3", "content_type": "audio/mpeg"}),
    "speechmatics": (transcribe_with_speechmatics_batch, {"filename": "a.mp3", "content_type": "audio/mpeg"}),
    "gladia": (transcribe_with_gladia_pre_recorded, {"filename": "a.mp3", "content_type": "audio/mpeg"}),
    "assemblyai": (transcribe_with_assemblyai_pre_recorded, {}),
}


class _Provider:
    """In-memory answers of the four providers. Deletes stay open until ``release`` is set."""

    def __init__(self, *, fails=False):
        self.fails = fails
        self.closed = False
        self.close_finished = asyncio.Event()
        self.deleted = []
        self.delete_started = asyncio.Event()
        self.release = asyncio.Event()

    async def close(self):
        self.closed = True
        self.close_finished.set()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.close()

    def _answer(self, payload, headers=None):
        body = json.dumps(payload).encode()

        class _Content:
            async def iter_chunked(self, _size):
                yield body

        response = SimpleNamespace(
            status=200, headers=headers or {}, content=_Content(), charset="utf-8", content_length=len(body)
        )
        response.read = AsyncMock(return_value=body)
        response.text = AsyncMock(return_value=body.decode())
        response.get_encoding = lambda: "utf-8"
        return contextlib.nullcontext(response)

    def post(self, url, **_kwargs):
        if "/upload/v1beta" in url:
            return self._answer({}, {"X-Goog-Upload-URL": "https://upload.invalid/session"})
        if url.startswith("https://upload.invalid"):
            return self._answer({"file": _GEMINI_FILE})
        if url.endswith("/interactions"):
            return self._answer({"status": "failed" if self.fails else "completed", "output_text": "finished"})
        return self._answer({"id": "job", "audio_url": "u", "upload_url": "u"})

    def get(self, url, **_kwargs):
        if "generativelanguage" in url:
            return self._answer(_GEMINI_FILE)
        status = "error" if self.fails else "done"
        return self._answer({"status": status, "job": {"status": status}, "text": "finished", "result": {}})

    @contextlib.asynccontextmanager
    async def delete(self, url, **_kwargs):
        self.delete_started.set()
        await self.release.wait()
        if self.closed:
            raise RuntimeError("session already closed")
        self.deleted.append(url.rsplit("/", 1)[1])
        yield SimpleNamespace(status=204)


def _transcribe(provider, session, tasks):
    transcribe, options = _DELETING_PROVIDERS[provider]
    return asyncio.create_task(
        transcribe(
            session=session, api_key="test-key", audio_source=b"audio", language="de", cleanup_tasks=tasks, **options
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("provider", _DELETING_PROVIDERS)
async def test_a_dictation_ends_before_the_provider_deleted_its_copy(provider, fails):
    session, tasks = _Provider(fails=fails), AsyncTaskSupervisor(owner="test")
    result = _transcribe(provider, session, tasks)
    if fails:
        with pytest.raises(ProviderTransportError):
            await asyncio.wait_for(result, 10)
    else:
        assert await asyncio.wait_for(result, 10)
    assert session.deleted == [] and tasks.pending_count == 1

    # Shutdown drains the owner before it closes the HTTP session.
    session.release.set()
    assert await tasks.drain(timeout_seconds=10) == 0
    assert session.deleted == ["x" if provider == "gemini" else "job"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("provider", _DELETING_PROVIDERS)
async def test_a_copy_is_deleted_inline_when_nothing_can_own_the_deletion(provider, sealed):
    session = _Provider()
    tasks = AsyncTaskSupervisor(owner="test") if sealed else None
    if tasks is not None:
        tasks.seal()
    result = _transcribe(provider, session, tasks)
    await asyncio.wait_for(session.delete_started.wait(), 10)
    assert not result.done()
    session.release.set()
    await asyncio.wait_for(result, 10)
    assert len(session.deleted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("supervised", [False, True])
@pytest.mark.parametrize("provider", _DELETING_PROVIDERS)
async def test_cancellation_during_submit_response_close_still_deletes_the_known_copy(provider, supervised):
    closing = asyncio.Event()

    class _ClosingResponse(_Provider):
        @contextlib.asynccontextmanager
        async def post(self, url, **kwargs):
            async with super().post(url, **kwargs) as response:
                yield response
                # aiohttp can still be joining its writer after we parsed the ID.
                if url.endswith(("/transcript", "/pre-recorded", "/jobs/", "/session")):
                    closing.set()
                    await asyncio.Event().wait()

    session = _ClosingResponse()
    session.release.set()
    tasks = AsyncTaskSupervisor(owner="test") if supervised else None
    result = _transcribe(provider, session, tasks)
    await asyncio.wait_for(closing.wait(), 5)
    result.cancel()
    with pytest.raises(asyncio.CancelledError):
        await result
    if tasks is not None:
        assert await tasks.close(timeout_seconds=5) == 0
    assert session.deleted == ["x" if provider == "gemini" else "job"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "deleted"), [("files/known", ["known"]), ("", []), ("files/../other", []), ("models/other", [])]
)
async def test_gemini_releases_only_a_named_file_even_if_the_upload_response_lacks_a_uri(name, deleted):
    class _MissingUri(_Provider):
        def post(self, url, **kwargs):
            if url.endswith("/session"):
                return self._answer({"file": {"name": name}})
            return super().post(url, **kwargs)

    session = _MissingUri()
    session.release.set()
    with pytest.raises(ProviderTransportError, match="missing_file_uri"):
        await _transcribe("gemini", session, None)
    assert session.deleted == deleted


@pytest.mark.asyncio
async def test_cancelling_an_inline_gemini_delete_still_closes_the_local_spool(monkeypatch):
    session = _Provider()
    spool = io.BytesIO(b"audio")
    monkeypatch.setattr(cloud_async_stt, "_spool_gemini_audio_source", lambda _source: (spool, 5))
    result = asyncio.create_task(
        transcribe_with_gemini_audio(
            session=session, api_key="fixture", audio_source=object(), language="de", **_DELETING_PROVIDERS["gemini"][1]
        )
    )
    await asyncio.wait_for(session.delete_started.wait(), 5)
    result.cancel()
    with pytest.raises(asyncio.CancelledError):
        await result
    assert spool.closed


@pytest.mark.asyncio
async def test_a_processor_that_opens_its_own_session_must_finish_the_delete_before_exit(monkeypatch):
    session = _Provider()
    monkeypatch.setattr(buffered_stt.aiohttp, "ClientSession", lambda: session)
    tasks = AsyncTaskSupervisor(owner="test")
    processor = SpeechmaticsAsyncProcessor(api_key="fixture", language="de", base_url="https://provider.invalid")
    processor.prepare_for_dictation(cleanup_tasks=tasks)
    result = asyncio.create_task(processor._transcribe(io.BytesIO(b"audio"), "audio.wav", "audio/wav"))
    try:
        await asyncio.wait_for(session.delete_started.wait(), 5)
        assert not result.done()
        assert not session.closed
    finally:
        session.release.set()
        await asyncio.wait_for(result, 5)
        assert await tasks.close(timeout_seconds=5) == 0
    assert session.deleted == ["job"]
    assert session.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _DELETING_PROVIDERS)
async def test_a_late_dictation_delete_keeps_its_session_after_the_shutdown_drain(provider):
    transport = ProviderHttpTransport()
    transport._session = session = _Provider()
    tasks = AsyncTaskSupervisor(owner="test")
    view = await transport.session_view(provider=provider)
    # A slow finalizer can hand off the delete after the regular bounded
    # supervisor drain and immediately before the controller closes its pool.
    assert await tasks.drain(timeout_seconds=0) == 0
    assert await _transcribe(provider, view, tasks)
    await asyncio.wait_for(session.delete_started.wait(), 5)
    closes = [asyncio.create_task(transport.close()) for _ in range(2)]
    try:
        done, _ = await asyncio.wait(closes, timeout=0.02, return_when=asyncio.FIRST_COMPLETED)
        assert not done
        assert not session.closed
    finally:
        session.release.set()
        assert await tasks.drain(timeout_seconds=5) == 0
        assert await asyncio.wait_for(asyncio.gather(*closes), 5) == [True, True]
    assert session.deleted == ["x" if provider == "gemini" else "job"]
    assert session.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _DELETING_PROVIDERS)
async def test_shutdown_during_the_first_upload_keeps_the_session_until_the_delete(provider):
    submitting, finish_submit = asyncio.Event(), asyncio.Event()

    class _SlowUpload(_Provider):
        @contextlib.asynccontextmanager
        async def post(self, url, **kwargs):
            submitting.set()
            await finish_submit.wait()
            async with super().post(url, **kwargs) as response:
                yield response

    transport = ProviderHttpTransport()
    transport._session = session = _SlowUpload()
    tasks = AsyncTaskSupervisor(owner="test")
    view = await transport.session_view(provider=provider)
    result = _transcribe(provider, view, tasks)
    try:
        await asyncio.wait_for(submitting.wait(), 5)
        assert await transport.close() is False
        assert not session.closed
        finish_submit.set()
        await asyncio.wait_for(session.delete_started.wait(), 5)
        # A late shutdown must not put a slow DELETE back on the text path.
        assert await asyncio.wait_for(asyncio.shield(result), 5)
        assert not session.closed
        session.release.set()
        # No second call to close() should be needed to finish teardown.
        await asyncio.wait_for(session.close_finished.wait(), 5)
    finally:
        finish_submit.set()
        session.release.set()
        await asyncio.gather(result, return_exceptions=True)
        assert await tasks.drain(timeout_seconds=5) == 0
        assert await transport.close()
    assert session.deleted == ["x" if provider == "gemini" else "job"]
    assert session.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", [None, "dispatch", "writer"])
async def test_late_stalled_deletes_share_one_deadline_and_join_before_caller_cancellation(monkeypatch, stall):
    monkeypatch.setattr(provider_http, "_LATE_DELETE_GRACE_SECONDS", 0.05)
    cancelled_before_close = []
    stalled = asyncio.Event()

    class _Stalled(_Provider):
        @contextlib.asynccontextmanager
        async def delete(self, url, **kwargs):
            try:
                async with super().delete(url, **kwargs) as response:
                    yield response
            except asyncio.CancelledError:
                # The regular supervisor also handles a transport that eats
                # one cancellation while it waits for its writer to stop.
                if url.endswith("/files/x"):
                    if stall == "writer":
                        stalled.set()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self.release.wait()
                cancelled_before_close.append(not self.closed)
                raise

    transport = ProviderHttpTransport()
    transport._session = session = _Stalled()
    tasks = AsyncTaskSupervisor(owner="test")
    for provider in _DELETING_PROVIDERS:
        view = await transport.session_view(provider=provider)
        assert await _transcribe(provider, view, tasks)
    assert tasks.pending_count == len(_DELETING_PROVIDERS)
    loop = asyncio.get_running_loop()
    now = loop.time
    deletes = tuple(transport._pending_deletes)

    def clock():
        # Simulate starvation longer than the 250 ms budget, either between
        # cancel() and delivery or inside the first cancellation handler.
        if stall == "dispatch" and any(task.cancelling() for task in deletes):
            stalled.set()
        return now() + (0.32 if stalled.is_set() else 0.0)

    monkeypatch.setattr(loop, "time", clock)
    close = asyncio.create_task(transport.close())
    await asyncio.sleep(0)
    close.cancel()
    await asyncio.sleep(0)
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(close, 5)
    try:
        assert stalled.is_set() == (stall is not None)
        assert session.closed
        assert tasks.pending_count == 0
        assert cancelled_before_close == [True] * len(_DELETING_PROVIDERS)
        assert await transport.close()
    finally:
        session.release.set()
        await tasks.close(timeout_seconds=1, cancel=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", [False, True])
async def test_controller_drains_a_live_provider_delete_before_closing_http(
    monkeypatch, controller_database, offline_audio_inventory, stalled
):
    from src import web_api

    supervisor = AsyncTaskSupervisor(owner="test")
    monkeypatch.setattr(_AnalyzerCache, "_cleanup_task_supervisor", supervisor)
    monkeypatch.setattr(web_api, "ScriberPipeline", ScriberPipeline)
    transport = ProviderHttpTransport()
    transport._session = session = _Provider()
    controller = web_api.ScriberWebController(
        asyncio.get_running_loop(), provider_http_transport=transport, local_polisher=SimpleNamespace(close=AsyncMock())
    )
    try:
        view = await transport.session_view(provider="gladia_async")
        assert await _transcribe("gladia", view, supervisor)
        await asyncio.wait_for(session.delete_started.wait(), 5)
        if not stalled:
            asyncio.get_running_loop().call_later(0.02, session.release.set)
        pending = await controller.drain_background_tasks_for_shutdown(timeout_seconds=0.05 if stalled else 15.0)
        assert pending == int(stalled)
        assert session.deleted == ([] if stalled else ["job"])
        assert session.closed
        assert supervisor.pending_count == 0
    finally:
        session.release.set()
        await supervisor.close(timeout_seconds=1, cancel=True)
        await transport.close()
        controller.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _DELETING_PROVIDERS)
@pytest.mark.parametrize("supervised", [True, False])
async def test_delete_timeout_does_not_replace_a_transcript_or_trigger_a_second_request(provider, supervised):
    redirects = []

    class _Timeout(_Provider):
        def delete(self, url, **kwargs):
            self.deleted.append(url.rsplit("/", 1)[1])
            redirects.append(kwargs.get("allow_redirects"))
            raise TimeoutError("provider detail")

    session = _Timeout()
    tasks = AsyncTaskSupervisor(owner="test") if supervised else None
    payload = await _transcribe(provider, session, tasks)
    if tasks is not None:
        assert await tasks.close(timeout_seconds=5) == 0
    assert payload.get("output_text", payload.get("text")) == "finished"
    assert session.deleted == ["x" if provider == "gemini" else "job"]
    assert redirects == [False]


# ID3v2 with an empty body, one MPEG-2 Layer III header, then the PCM for comparison.
_MP3_HEADER = b"ID3\4\0\0\0\0\0\0\xff\xf3"
_FAKE_MP3 = f"import sys; open(sys.argv[1], 'wb').write({_MP3_HEADER!r} + sys.stdin.buffer.read())"


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", ["used", "format_changed", "encoder_failed", "not_mp3", "no_ffmpeg"])
async def test_a_dictation_is_encoded_while_the_user_speaks(monkeypatch, candidate):
    script = {
        "encoder_failed": "raise SystemExit(3)",
        "not_mp3": "import sys; open(sys.argv[1], 'wb').write(b'RIFF' + sys.stdin.buffer.read())",
    }.get(candidate, _FAKE_MP3)
    monkeypatch.setattr(buffered_stt, "find_media_tool", lambda _n: None if candidate == "no_ffmpeg" else "ffmpeg")
    monkeypatch.setattr(buffered_stt, "mp3_capture_args", lambda *_a, **_k: [sys.executable, "-I", "-S", "-c", script])
    after_stop = []

    @contextlib.asynccontextmanager
    async def encode_after_stop(source, **_kwargs):
        with wave.open(str(source), "rb") as wav:
            after_stop.append(wav.getframerate())
            target = source.with_name("after-stop.mp3")
            target.write_bytes(_MP3_HEADER + wav.readframes(wav.getnframes()))
        yield SimpleNamespace(path=target, content_type="audio/mpeg", implementation="after stop")

    monkeypatch.setattr(audio_prepare, "prepare_provider_audio_file", encode_after_stop)
    uploads = []

    async def upload(*, audio_source, filename, content_type, **_kwargs):
        uploads.append((filename, content_type, audio_source.read()))
        return {"results": {"channels": [{"alternatives": [{"transcript": "finished"}]}]}}

    monkeypatch.setattr(cloud_async_stt, "transcribe_with_deepgram_pre_recorded", upload)
    processor = DeepgramAsyncProcessor(api_key="test-key", language="de", session=object())
    processor.push_frame = AsyncMock()
    processor.prepare_for_dictation(cleanup_tasks=None)
    for _recording in range(2):
        uploads.clear()
        after_stop.clear()
        pcm = b""
        rates = [16_000] * 4 + ([48_000] if candidate == "format_changed" else [])
        for index, rate in enumerate(rates):
            part = bytes([index + 1, 0]) * 512
            pcm += part
            await processor.process_frame(
                InputAudioRawFrame(audio=part, sample_rate=rate, num_channels=1), FrameDirection.DOWNSTREAM
            )
        await processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)
        # Every route uploads the complete recording as the same kind of file.
        assert uploads == [(uploads[0][0], "audio/mpeg", _MP3_HEADER + pcm)] and uploads[0][0].endswith(".mp3")
        assert after_stop == ([] if candidate == "used" else [rates[-1]])
    texts = [c.args[0].text for c in processor.push_frame.call_args_list if isinstance(c.args[0], TranscriptionFrame)]
    assert texts == ["finished", "finished"]


class _BrokenFile:
    """An encoded recording whose disk fails while Scriber reads or closes it."""

    def __init__(self, stream, broken):
        self._stream, self._broken = stream, broken

    def __getattr__(self, name):
        if name == self._broken:
            self._stream.close()
            return Mock(side_effect=OSError("disk"))
        return getattr(self._stream, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["seek", "read", "close", "launch hangs"])
async def test_a_local_problem_with_the_early_upload_never_costs_the_text(monkeypatch, problem):
    monkeypatch.setattr(buffered_stt, "find_media_tool", lambda _name: "ffmpeg")
    monkeypatch.setattr(
        buffered_stt, "mp3_capture_args", lambda *_a, **_k: [sys.executable, "-I", "-S", "-c", _FAKE_MP3]
    )
    release = threading.Event()
    if problem == "launch hangs":
        monkeypatch.setattr(capture_time_encoder, "_FINISH_TIMEOUT_SECONDS", 1.0)
        monkeypatch.setattr(capture_time_encoder.subprocess, "Popen", lambda *_a, **_k: release.wait(20) and None)
    else:
        opened = capture_time_encoder._open_then_delete
        monkeypatch.setattr(capture_time_encoder, "_open_then_delete", lambda path: _BrokenFile(opened(path), problem))
    after_stop = []

    @contextlib.asynccontextmanager
    async def encode_after_stop(source, **_kwargs):
        after_stop.append(source)
        yield SimpleNamespace(path=source, content_type="audio/mpeg", implementation="after stop")

    monkeypatch.setattr(audio_prepare, "prepare_provider_audio_file", encode_after_stop)
    answer = {"results": {"channels": [{"alternatives": [{"transcript": "finished"}]}]}}
    upload = AsyncMock(return_value=answer)
    monkeypatch.setattr(cloud_async_stt, "transcribe_with_deepgram_pre_recorded", upload)
    processor = DeepgramAsyncProcessor(api_key="test-key", language="de", session=object())
    processor.push_frame = AsyncMock()
    processor.prepare_for_dictation(cleanup_tasks=None)
    await processor.process_frame(
        InputAudioRawFrame(audio=b"\1\0" * 4000, sample_rate=16_000, num_channels=1), FrameDirection.DOWNSTREAM
    )
    # The shortest stop budget of a dictation is 12 seconds, for everything.
    async with asyncio.timeout(4):
        await processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)
    release.set()
    frames = [call.args[0] for call in processor.push_frame.call_args_list]
    assert [frame.text for frame in frames if isinstance(frame, TranscriptionFrame)] == ["finished"]
    assert not any(isinstance(frame, ErrorFrame) for frame in frames)
    # Never pay twice because of a local file.
    upload.assert_awaited_once()
    assert len(after_stop) == (0 if problem == "close" else 1)


@pytest.mark.asyncio
async def test_shutdown_still_asks_the_provider_to_delete_the_recording():
    requests, answered, waiting = [], [], asyncio.Event()

    @contextlib.asynccontextmanager
    async def delete(url, **_kwargs):
        requests.append(url.rsplit("/", 2)[1])
        if len(requests) == 1:
            waiting.set()
            await asyncio.Event().wait()
        # The supervisor cancels again every 50 ms while this answer is on its way.
        await asyncio.sleep(0.3)
        answered.append(url.rsplit("/", 2)[1])
        yield SimpleNamespace(status=204)

    tasks = AsyncTaskSupervisor(owner="test")
    session = SimpleNamespace(delete=delete)
    tasks.spawn(_delete_soniox_resources(session, "https://soniox.invalid/v1", {}, "file", "text"), name="cleanup")
    await waiting.wait()
    assert await tasks.close(timeout_seconds=0.01) == 1
    assert await tasks.drain(timeout_seconds=5, cancel=True) == 0
    assert requests == ["transcriptions", "files"]
    assert answered == ["files"]


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["exception", "overload"])
async def test_a_recording_with_a_gap_is_never_uploaded(monkeypatch, problem):
    upload = capture_time_encoder.CaptureTimeUpload(
        "test", lambda *_a: [sys.executable, "-I", "-S", "-c", _FAKE_MP3], suffix=".mp3"
    )
    upload.offer(b"\1\0" * 100, sample_rate=16_000, channels=1)
    encoder = upload._encoder
    if problem == "exception":
        monkeypatch.setattr(encoder, "offer", Mock(side_effect=MemoryError))
    else:
        monkeypatch.setattr(encoder, "_queue_capacity", 0)
    upload.offer(b"\2\0" * 100, sample_rate=16_000, channels=1)
    upload.offer(b"\3\0" * 100, sample_rate=16_000, channels=1)
    assert await upload.finish() is None
    await asyncio.wait_for(asyncio.wrap_future(encoder._runner), 10)
    assert encoder._output is None


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["open", "close"])
async def test_a_problem_with_the_stored_mp3_never_becomes_a_provider_error(monkeypatch, problem):
    encoded = io.BytesIO(_MP3_HEADER + b"\0" * 100)
    path_open = Path.open

    def broken_open(self, mode="r", *args, **kwargs):
        if self.name != "capture.mp3" or mode != "rb":
            return path_open(self, mode, *args, **kwargs)
        if problem == "open":
            raise PermissionError("held by a scanner")
        return _BrokenFile(path_open(self, mode, *args, **kwargs), "close")

    @contextlib.asynccontextmanager
    async def encode_after_stop(source, **_kwargs):
        yield SimpleNamespace(path=source, implementation="after stop")

    monkeypatch.setattr(Path, "open", broken_open)
    monkeypatch.setattr(audio_prepare, "prepare_provider_audio_file", encode_after_stop)
    async with prepare_provider_wav_stream(
        io.BytesIO(b"RIFF"), provider="deepgram_async", model="nova-3", captured_mp3=CapturedMp3(encoded, 1)
    ) as (_upload, prepared):
        implementation = prepared.implementation
    assert implementation == ("after stop" if problem == "open" else CAPTURE_TIME_MP3)


@pytest.mark.parametrize("options", [{"base_url": "https://speech.example.test/v2"}, {"raw_transport": object()}])
def test_a_route_that_uploads_wav_starts_no_mp3_encoder(options):
    processor = SpeechmaticsAsyncProcessor(api_key="test-key", language="de", **options)
    processor.prepare_for_dictation(cleanup_tasks=None)
    assert processor._capture_upload is None


@pytest.mark.asyncio
@pytest.mark.parametrize("rate,channels", [(16_000, 1), (48_000, 2)])
async def test_capture_time_mp3_has_the_same_bytes_as_the_mp3_made_after_stop(tmp_path, rate, channels):
    ffmpeg = find_media_tool("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is unavailable")
    pcm = b"".join((index * 7919 % 20_000 - 10_000).to_bytes(2, "little", signed=True) for index in range(rate))
    source, target = tmp_path / "source.wav", tmp_path / "after-stop.mp3"
    with wave.open(str(source), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    command = mp3_transcode_args(ffmpeg, source, target)
    await asyncio.to_thread(subprocess.run, command, check=True, capture_output=True, timeout=60)

    encoder = CaptureTimeFfmpegEncoder(
        mp3_capture_args(ffmpeg, sample_rate=rate, channels=channels),
        sample_rate=rate,
        channels=channels,
        output_suffix=".mp3",
    )
    for start in range(0, len(pcm), 7_012):
        assert encoder.offer(pcm[start : start + 7_012], sample_rate=rate, channels=channels)
    with await encoder.finish() as encoded:
        assert encoded.read() == target.read_bytes()
        async with prepare_provider_wav_stream(
            open(source, "rb"),
            provider="deepgram_async",
            model="nova-3",
            captured_mp3=CapturedMp3(encoded, 1000 // channels),
        ) as (upload, prepared):
            assert prepared.implementation == CAPTURE_TIME_MP3 and prepared.path.suffix == ".mp3"
            assert upload.read() == target.read_bytes()
    assert not prepared.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fits", [True, False])
async def test_openrouter_probes_a_dictation_only_when_it_must_be_split(monkeypatch, tmp_path, fits):
    recording = tmp_path / "source.mp3"
    recording.write_bytes(_MP3_HEADER + b"audio")
    if not fits:
        monkeypatch.setattr(openrouter_audio, "OPENROUTER_STT_MAX_AUDIO_BYTES", 4)
    probes = []

    def probe(path):
        probes.append(path)
        raise audio_prepare.AudioFormatProbeError("probed")

    monkeypatch.setattr(openrouter_audio, "probe_audio_input_file", probe)
    submit = AsyncMock(return_value={"text": "finished"})
    monkeypatch.setattr(cloud_async_stt, "transcribe_with_openrouter_audio_transcription", submit)
    processor = OpenRouterSTTProcessor(api_key="test-key", language="de", session=object())
    with recording.open("rb") as stream:
        processor._captured_mp3 = CapturedMp3(stream, 1)
        if fits:
            assert await processor._transcribe_wav(stream) == "finished"
        else:
            with pytest.raises(audio_prepare.AudioFormatProbeError):
                await processor._transcribe_wav(stream)
    assert bool(probes) is not fits and submit.await_count == int(fits)


@pytest.mark.asyncio
@pytest.mark.parametrize("app_owned", [False, True])
async def test_live_start_gives_detached_deletes_an_owner_only_on_the_app_session(monkeypatch, app_owned):
    class Prepared(Exception):
        pass

    owners = []

    def prepare(*, cleanup_tasks):
        owners.append(cleanup_tasks)
        raise Prepared

    monkeypatch.setattr(pipeline_module, "_resolve_live_mic_capture_device", lambda _manager: (None, False))
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    transport = SimpleNamespace(session_view=AsyncMock(return_value=object())) if app_owned else None
    pipeline = ScriberPipeline(service_name="gladia_async", provider_http_transport=transport)
    monkeypatch.setattr(pipeline, "_create_stt_service", lambda _s: SimpleNamespace(prepare_for_dictation=prepare))
    with pytest.raises(Prepared):
        await pipeline.start()
    # A session that ends with the recording could no longer send the deletes.
    assert owners == [_AnalyzerCache._cleanup_task_supervisor if app_owned else None]
