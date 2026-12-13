import asyncio
import base64
import io
import json
import threading
import wave
from functools import partial

import pytest
from pipecat.frames.frames import EndFrame, InputAudioRawFrame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection

from src.cloud_async_stt import (
    OPENROUTER_MAI_TRANSCRIBE_MODEL,
    OPENROUTER_STT_URL,
    OpenRouterSTTProcessor,
    SpeechmaticsAsyncProcessor,
    _build_openrouter_stt_json_body,
    _delete_speechmatics_job,
    _pcm_stream_to_wav,
    _wait_for_gemini_file_active,
    deepgram_transcript_payload_to_text,
    gemini_language_codes,
    gemini_transcript_payload_to_text,
    openai_transcript_payload_to_text,
    speechmatics_transcript_payload_to_text,
    transcribe_openrouter_file,
    transcribe_with_deepgram_pre_recorded,
    transcribe_with_gemini_audio,
    transcribe_with_openai_audio_transcription,
    transcribe_with_openrouter_audio_transcription,
)
from src.config import Config
from src.core.provider_errors import ProviderTransportError
from src.microphone import RustCaptureWavArtifact
from src.runtime.audio_spool import create_pcm_spool
from src.runtime.media_tools import find_media_tool


def test_pcm_stream_to_wav_reads_source_in_bounded_chunks():
    class TrackingStream(io.BytesIO):
        read_sizes: list[int]

        def __init__(self, value: bytes):
            super().__init__(value)
            self.read_sizes = []

        def read(self, size: int = -1) -> bytes:
            self.read_sizes.append(size)
            return super().read(size)

    pcm = b"\x01\x02" * (1024 * 1024 + 17)
    source = TrackingStream(pcm)
    wav_source = _pcm_stream_to_wav(source, 16_000, 1)
    try:
        assert source.read_sizes
        assert all(size == 1024 * 1024 for size in source.read_sizes)
        with wave.open(wav_source, "rb") as reader:
            assert reader.getframerate() == 16_000
            assert reader.getnchannels() == 1
            assert reader.readframes(reader.getnframes()) == pcm
    finally:
        wav_source.close()


def test_reserved_pcm_spool_becomes_wav_without_copying_payload():
    pcm = b"\x01\x02" * 32_000
    source = create_pcm_spool(reserve_wav_header=True)
    source.write(pcm)

    wav_source = _pcm_stream_to_wav(
        source,
        16_000,
        1,
        reserved_wav_header=True,
        pcm_size=len(pcm),
    )
    try:
        assert wav_source is source
        with wave.open(wav_source, "rb") as reader:
            assert reader.getframerate() == 16_000
            assert reader.getnchannels() == 1
            assert reader.getnframes() == 32_000
            assert reader.readframes(reader.getnframes()) == pcm
    finally:
        wav_source.close()


def test_openrouter_json_body_reads_audio_in_bounded_base64_chunks():
    class TrackingStream(io.BytesIO):
        def __init__(self, value: bytes):
            super().__init__(value)
            self.read_sizes: list[int] = []

        def read(self, size: int = -1) -> bytes:
            self.read_sizes.append(size)
            return super().read(size)

    audio = b"\x00\x01\x02" * (300_000 + 1)
    source = TrackingStream(audio)
    body = _build_openrouter_stt_json_body(
        source,
        model=OPENROUTER_MAI_TRANSCRIBE_MODEL,
        audio_format="wav",
        language="de",
    )
    try:
        payload = json.loads(body.read())
    finally:
        body.close()

    assert source.read_sizes
    assert source.read_sizes[-1] > 0
    assert len(set(source.read_sizes)) == 1
    assert source.read_sizes[0] < len(audio)
    assert base64.b64decode(payload["input_audio"]["data"], validate=True) == audio
    assert payload["input_audio"]["format"] == "wav"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, "microsoft/mai-transcribe-2", "microsoft/mai-transcribe-1.5"])
async def test_openrouter_wav_file_preserves_model_specific_json_contract(model, tmp_path):
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"text":"Hallo von MAI","usage":{"seconds":1.25}}'

    class Session:
        url = ""
        headers: dict[str, str]
        raw_body = b""

        def post(self, url, **kwargs):
            self.url = url
            self.headers = kwargs["headers"]
            self.raw_body = kwargs["data"].read()
            return Response()

    session = Session()
    audio = b"RIFF-openrouter-test-audio"
    wav = tmp_path / "dictation.wav"
    wav.write_bytes(audio)
    payload = await transcribe_openrouter_file(
        session=session,
        api_key="openrouter-secret",
        path=wav,
        content_type="audio/wav",
        **({"model": model} if model is not None else {}),
        language="de-DE",
        request_word_timestamps=True,
    )
    request = json.loads(session.raw_body)

    assert session.url == OPENROUTER_STT_URL
    assert session.headers["Authorization"] == "Bearer openrouter-secret"
    assert session.headers["Content-Type"] == "application/json"
    if model is None:
        assert request.pop("timestamp_granularities") == ["word"]
        assert request.pop("provider") == {
            "options": {"azure": {"enhancedMode": {"enabled": True, "modelOptions": {"transcribeStyle": "clean"}}}}
        }
    assert request == {
        "model": model or "microsoft/mai-transcribe-2.5",
        "input_audio": {
            "data": base64.b64encode(audio).decode("ascii"),
            "format": "wav",
        },
        "response_format": "verbose_json" if model is None else "json",
        "temperature": 0,
        "language": "de",
    }
    assert payload["text"] == "Hallo von MAI"


@pytest.mark.asyncio
async def test_openrouter_stt_rejects_unverified_models_before_upload():
    with pytest.raises(ValueError, match="no verified exact model contract"):
        await transcribe_with_openrouter_audio_transcription(
            session=object(),
            api_key="test-key",
            audio_source=b"RIFF-audio",
            filename="audio.wav",
            content_type="audio/wav",
            model="microsoft/mai-transcribe-custom",
            language="de",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "rejected", "cancelled"])
async def test_openrouter_live_wav_uploads_real_mp3_and_cleans_on_every_exit(monkeypatch, tmp_path, outcome):
    from src import cloud_async_stt
    from src.audio_prepare import probe_audio_input_file
    from src.core.provider_audio_formats import AudioInputFormat

    if not find_media_tool("ffmpeg") or not find_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are unavailable")

    monkeypatch.setattr(
        cloud_async_stt.tempfile,
        "TemporaryDirectory",
        partial(cloud_async_stt.tempfile.TemporaryDirectory, dir=tmp_path),
    )
    source = io.BytesIO()
    with wave.open(source, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(b"\x01\x00" * 16_000)
    original = source.getvalue()

    class Response:
        status = 413 if outcome == "rejected" else 200

        async def __aenter__(self):
            if outcome == "cancelled":
                raise asyncio.CancelledError
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"error":{"code":413}}' if outcome == "rejected" else '{"text":"Hallo"}'

    class Session:
        calls = 0
        body = None

        def post(self, url, **kwargs):
            self.calls += 1
            self.body = kwargs["data"]
            assert url == OPENROUTER_STT_URL
            assert kwargs["headers"]["Content-Type"] == "application/json"
            request = json.load(self.body)
            assert request["model"] == "microsoft/mai-transcribe-2.5"
            assert request["provider"]["options"]["azure"]["enhancedMode"] == {
                "enabled": True,
                "modelOptions": {"transcribeStyle": "clean"},
            }
            assert request["response_format"] == "json"
            assert "timestamp_granularities" not in request
            assert request["input_audio"]["format"] == "mp3"
            audio = base64.b64decode(request["input_audio"]["data"], validate=True)
            assert len(audio) < len(original)
            # Inspect the real encoded payload, not merely its filename/label.
            uploaded = tmp_path / "uploaded.mp3"
            uploaded.write_bytes(audio)
            probe = probe_audio_input_file(uploaded)
            assert probe.audio_format == AudioInputFormat.MP3
            assert probe.channels == 1
            assert 950 <= probe.duration_ms <= 1_200
            uploaded.unlink()
            return Response()

    session = Session()
    processor = OpenRouterSTTProcessor(api_key="inert-test-key", language="de", session=session)
    try:
        if outcome == "success":
            assert await processor._transcribe_wav(source) == "Hallo"
        else:
            with pytest.raises(ProviderTransportError if outcome == "rejected" else asyncio.CancelledError):
                await processor._transcribe_wav(source)
        assert session.calls == 1
        assert session.body.closed
        assert not source.closed
        assert source.getvalue() == original
        assert list(tmp_path.iterdir()) == []
    finally:
        source.close()
        processor._buffer.close()


@pytest.mark.asyncio
async def test_speechmatics_async_uses_rust_capture_wav_lease_and_releases_it():
    pcm = b"\x01\x00" * 160
    local_wav = io.BytesIO()
    with wave.open(local_wav, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(pcm)
    wav_bytes = local_wav.getvalue()

    class Artifact:
        released = False
        opened = False

        def matches_pcm(self, *, sample_rate, channels, pcm_bytes):
            return (sample_rate, channels, pcm_bytes) == (16_000, 1, len(pcm))

        def open(self):
            self.opened = True
            return io.BytesIO(wav_bytes)

        async def open_async(self):
            return self.open()

        async def release_async(self):
            self.released = True
            return True

    artifact = Artifact()
    processor = SpeechmaticsAsyncProcessor(
        api_key="test-key",
        language="en",
        session=object(),
    )
    captured = []

    async def push(frame, direction):
        captured.append((frame, direction))

    async def transcribe(wav_source):
        assert wav_source.read() == wav_bytes
        assert processor._audio_preparation_implementation == "wav_pcm16_file_v1"
        return "leased transcript"

    processor.push_frame = push
    processor._transcribe_wav = transcribe
    assert processor.adopt_capture_wav_artifact(artifact) is True

    await processor.process_frame(
        InputAudioRawFrame(audio=pcm, sample_rate=16_000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

    assert artifact.opened is True
    assert artifact.released is True
    assert any(
        isinstance(frame, TranscriptionFrame) and frame.text == "leased transcript" for frame, _direction in captured
    )
    assert processor.adopt_capture_wav_artifact(Artifact()) is False


@pytest.mark.asyncio
async def test_speechmatics_async_cancel_during_rust_wav_open_closes_before_release(
    tmp_path,
    monkeypatch,
):
    pcm = b"\x01\x00" * 160
    lease_id = "323456781234423481234567890abcde"
    path = tmp_path / f"{lease_id}.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(pcm)

    open_started = threading.Event()
    allow_open = threading.Event()
    opened_handle = None
    release_calls = []

    def shell_call(command, payload, **_kwargs):
        assert opened_handle is not None
        assert opened_handle.closed is True
        path.unlink()
        release_calls.append((command, payload))
        return {"success": True, "payload": {"released": True}}

    artifact = RustCaptureWavArtifact(
        {
            "schemaVersion": "1",
            "leaseId": lease_id,
            "path": str(path),
            "format": "wav_pcm16",
            "contentType": "audio/wav",
            "owner": "pythonBackendLease",
            "cleanupCommand": "audioCaptureArtifactRelease",
            "byteLength": len(pcm) + 44,
            "pcmBytes": len(pcm),
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
        },
        shell_call=shell_call,
    )
    original_open = artifact.open

    def blocking_open():
        nonlocal opened_handle
        open_started.set()
        if not allow_open.wait(timeout=2.0):
            raise TimeoutError("test did not release artifact open")
        opened_handle = original_open()
        return opened_handle

    monkeypatch.setattr(artifact, "open", blocking_open)
    processor = SpeechmaticsAsyncProcessor(
        api_key="test-key",
        language="en",
        session=object(),
    )

    async def push(_frame, _direction):
        return None

    async def unexpected_transcribe(_wav_source):
        raise AssertionError("canceled artifact open must not start provider work")

    processor.push_frame = push
    processor._transcribe_wav = unexpected_transcribe
    assert processor.adopt_capture_wav_artifact(artifact) is True
    await processor.process_frame(
        InputAudioRawFrame(audio=pcm, sample_rate=16_000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )

    terminal_task = asyncio.create_task(processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM))
    try:
        assert await asyncio.to_thread(open_started.wait, 1.0)
        terminal_task.cancel()
        await asyncio.sleep(0)
        assert terminal_task.done() is False
    finally:
        allow_open.set()

    with pytest.raises(asyncio.CancelledError):
        await terminal_task

    assert opened_handle is not None
    assert opened_handle.closed is True
    assert artifact.released is True
    assert path.exists() is False
    assert release_calls == [("audioCaptureArtifactRelease", {"leaseId": lease_id})]


@pytest.mark.asyncio
async def test_speechmatics_async_rust_wav_open_error_uses_pcm_spool_fallback(
    tmp_path,
    monkeypatch,
):
    pcm = b"\x03\x00" * 160
    lease_id = "423456781234423481234567890abcde"
    path = tmp_path / f"{lease_id}.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(pcm)

    release_calls = []

    def shell_call(command, payload, **_kwargs):
        path.unlink()
        release_calls.append((command, payload))
        return {"success": True, "payload": {"released": True}}

    artifact = RustCaptureWavArtifact(
        {
            "schemaVersion": "1",
            "leaseId": lease_id,
            "path": str(path),
            "format": "wav_pcm16",
            "contentType": "audio/wav",
            "owner": "pythonBackendLease",
            "cleanupCommand": "audioCaptureArtifactRelease",
            "byteLength": len(pcm) + 44,
            "pcmBytes": len(pcm),
            "sampleRate": 16_000,
            "channels": 1,
            "bitsPerSample": 16,
        },
        shell_call=shell_call,
    )
    open_calls = 0

    def failing_open():
        nonlocal open_calls
        open_calls += 1
        raise RuntimeError("normal Rust WAV open failure")

    monkeypatch.setattr(artifact, "open", failing_open)
    with pytest.raises(RuntimeError, match="normal Rust WAV open failure"):
        await artifact.open_async()

    processor = SpeechmaticsAsyncProcessor(
        api_key="test-key",
        language="en",
        session=object(),
    )
    captured = []

    async def push(frame, direction):
        captured.append((frame, direction))

    async def transcribe(wav_source):
        assert processor._audio_preparation_implementation == ("python_reserved_wav_header_v1")
        with wave.open(wav_source, "rb") as reader:
            assert reader.getframerate() == 16_000
            assert reader.getnchannels() == 1
            assert reader.readframes(reader.getnframes()) == pcm
        return "PCM spool fallback transcript"

    processor.push_frame = push
    processor._transcribe_wav = transcribe
    assert processor.adopt_capture_wav_artifact(artifact) is True
    await processor.process_frame(
        InputAudioRawFrame(audio=pcm, sample_rate=16_000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

    assert open_calls == 2
    assert artifact.released is True
    assert path.exists() is False
    assert release_calls == [("audioCaptureArtifactRelease", {"leaseId": lease_id})]
    assert any(
        isinstance(frame, TranscriptionFrame) and frame.text == "PCM spool fallback transcript"
        for frame, _direction in captured
    )


@pytest.mark.asyncio
async def test_speechmatics_job_cleanup_deletes_remote_job():
    class Response:
        status = 204

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Session:
        def __init__(self):
            self.calls = []

        def delete(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

    session = Session()
    await _delete_speechmatics_job(
        session=session,
        base_url="https://speechmatics.invalid/v2",
        api_key="secret",
        job_id="job-123",
    )

    assert session.calls[0][0].endswith("/jobs/job-123")
    assert session.calls[0][1]["headers"]["Authorization"] == "Bearer secret"


@pytest.mark.asyncio
async def test_gemini_large_seekable_audio_streams_to_file_upload(monkeypatch):
    class TrackingStream(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            if size < 0:
                raise AssertionError("large Gemini input must not be copied into one bytes object")
            return super().read(size)

    class Response:
        def __init__(self, *, text="", headers=None, status=200):
            self.status = status
            self._text = text
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return self._text

    class Session:
        def __init__(self):
            self.posts = []
            self.deletes = []
            self.responses = [
                Response(headers={"X-Goog-Upload-URL": "https://upload.invalid/file"}),
                Response(
                    text='{"file":{"name":"files/1","uri":"https://files.invalid/1","mimeType":"audio/wav","state":"ACTIVE"}}'
                ),
                Response(text='{"status":"completed","output_text":"hello"}'),
            ]

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            return self.responses.pop(0)

        def delete(self, url, **kwargs):
            self.deletes.append((url, kwargs))
            return Response(status=204)

    source = TrackingStream(b"large-audio-source")
    session = Session()
    payload = await transcribe_with_gemini_audio(
        session=session,
        api_key="key",
        audio_source=source,
        filename="audio.wav",
        content_type="audio/wav",
        language="en",
    )

    assert payload["output_text"] == "hello"
    assert session.posts[1][1]["data"] is source
    assert session.posts[1][1]["headers"]["Content-Length"] == str(len(b"large-audio-source"))
    interactions_url, interactions_request = session.posts[2]
    assert interactions_url.endswith("/v1beta/interactions")
    assert interactions_request["headers"] == {"x-goog-api-key": "key"}
    assert interactions_request["json"] == {
        "model": "gemini-3.5-transcribe",
        "input": [
            {
                "type": "audio",
                "uri": "https://files.invalid/1",
                "mime_type": "audio/wav",
            }
        ],
        "generation_config": {
            "transcription_config": {
                "language_codes": ["en-US"],
                "mode": {"type": "smart"},
            }
        },
        "store": False,
    }
    assert session.deletes[0][0].endswith("/files/1")


@pytest.mark.asyncio
async def test_gemini_small_audio_still_uses_files_and_frozen_interactions_model(monkeypatch):
    monkeypatch.setattr(Config, "GEMINI_STT_MODEL", "changed-after-route-freeze")

    class Response:
        def __init__(self, *, text="", headers=None, status=200):
            self.status = status
            self._text = text
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return self._text

    class Session:
        def __init__(self):
            self.posts = []
            self.responses = [
                Response(headers={"X-Goog-Upload-URL": "https://upload.invalid/file"}),
                Response(
                    text='{"file":{"name":"files/1","uri":"https://files.invalid/1","mimeType":"audio/wav","state":"ACTIVE"}}'
                ),
                Response(text='{"status":"completed","output_text":"hello"}'),
            ]

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            return self.responses.pop(0)

        def delete(self, _url, **_kwargs):
            return Response(status=204)

    session = Session()
    payload = await transcribe_with_gemini_audio(
        session=session,
        api_key="key",
        audio_source=io.BytesIO(b"small audio"),
        filename="audio.wav",
        content_type="audio/wav",
        model=Config.DEFAULT_GEMINI_STT_MODEL,
        language="de",
        custom_vocab="Scriber; Pipecat; Scriber",
        diarize=True,
    )

    assert payload["output_text"] == "hello"
    request = session.posts[2][1]
    assert request["json"]["model"] == Config.DEFAULT_GEMINI_STT_MODEL
    transcription = request["json"]["generation_config"]["transcription_config"]
    assert transcription == {
        "language_codes": ["de-DE"],
        "mode": {
            "type": "verbatim",
            "diarization_mode": "speaker",
            "timestamp_granularities": ["word"],
        },
        "custom_vocabulary": ["Scriber", "Pipecat"],
    }


def test_gemini_language_codes_and_output_text_contract():
    assert gemini_language_codes("auto") == []
    assert gemini_language_codes("de") == ["de-DE"]
    assert gemini_language_codes("es") == ["es-419"]
    assert gemini_language_codes("es-ES") == ["es-419"]
    assert gemini_language_codes("en-GB") == ["en-GB"]
    assert gemini_language_codes("not_a_language!") == []
    assert gemini_transcript_payload_to_text({"output_text": " hello "}) == "hello"


@pytest.mark.parametrize(
    ("response_payload", "code"),
    (
        (
            {
                "status": "failed",
                "errors": [{"message": "must not escape into the exception"}],
                "output_text": "partial transcript",
            },
            "interaction_failed",
        ),
        (
            {
                "status": "incomplete",
                "errors": [{"message": "must not escape into the exception"}],
                "output_text": "partial transcript",
            },
            "interaction_incomplete",
        ),
        (
            [{"status": "completed", "output_text": "must not escape into the exception"}],
            "interaction_invalid_response",
        ),
    ),
)
@pytest.mark.asyncio
async def test_gemini_rejects_invalid_http_200_interactions(monkeypatch, response_payload, code):
    from src import cloud_async_stt

    deleted_files: list[str] = []

    async def fake_upload(**_kwargs):
        return {
            "name": "files/1",
            "uri": "https://files.invalid/1",
            "mimeType": "audio/wav",
            "state": "ACTIVE",
        }

    async def fake_wait(*, file_info, **_kwargs):
        return file_info

    async def fake_delete(*, file_name, **_kwargs):
        deleted_files.append(file_name)

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return json.dumps(response_payload)

    class Session:
        def post(self, _url, **_kwargs):
            return Response()

    monkeypatch.setattr(cloud_async_stt, "_upload_gemini_file", fake_upload)
    monkeypatch.setattr(cloud_async_stt, "_wait_for_gemini_file_active", fake_wait)
    monkeypatch.setattr(cloud_async_stt, "_delete_gemini_file", fake_delete)

    with pytest.raises(ProviderTransportError, match=rf"code={code}") as raised:
        await transcribe_with_gemini_audio(
            session=Session(),
            api_key="key",
            audio_source=b"audio",
            filename="audio.wav",
            content_type="audio/wav",
            language="en",
        )
    assert raised.value.code == code
    assert deleted_files == ["files/1"]
    assert "must not escape" not in str(raised.value)
    assert "partial transcript" not in str(raised.value)


@pytest.mark.parametrize(
    "model",
    ["gemini-2.0-flash", "gemini-2.5-flash", "gemini-2.5-pro", "GEMINI-3.5-TRANSCRIBE"],
)
@pytest.mark.asyncio
async def test_gemini_rejects_incompatible_model_before_upload(model):
    class Session:
        def post(self, *_args, **_kwargs):
            raise AssertionError("Gemini model validation must run before Files API upload")

        def delete(self, *_args, **_kwargs):
            raise AssertionError("No Gemini file exists when model validation fails")

    with pytest.raises(ProviderTransportError, match=r"code=model_not_available") as raised:
        await transcribe_with_gemini_audio(
            session=Session(),  # type: ignore[arg-type]
            api_key="key",
            audio_source=b"audio",
            filename="audio.wav",
            content_type="audio/wav",
            model=model,
            language="en",
        )

    assert raised.value.code == "model_not_available"
    assert raised.value.retryable is False


@pytest.mark.asyncio
async def test_deepgram_request_uses_explicit_frozen_model(monkeypatch):
    monkeypatch.setattr(Config, "DEEPGRAM_MODEL", "changed-after-route-freeze")

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"results":{"channels":[]}}'

    class Session:
        def __init__(self):
            self.posts = []

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            return Response()

    session = Session()
    await transcribe_with_deepgram_pre_recorded(
        session=session,
        api_key="key",
        audio_source=b"audio",
        filename="audio.wav",
        content_type="audio/wav",
        model="frozen-deepgram-model",
        language="en",
    )

    assert session.posts[0][0] == "https://api.deepgram.com/v1/listen"
    assert ("model", "frozen-deepgram-model") in session.posts[0][1]["params"]


@pytest.mark.asyncio
async def test_gemini_file_upload_waits_until_remote_processing_is_active(monkeypatch):
    class Response:
        status = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"name":"files/1","uri":"https://files.invalid/1","state":"ACTIVE"}'

    class Session:
        def __init__(self):
            self.gets = []

        def get(self, url, **kwargs):
            self.gets.append((url, kwargs))
            return Response()

    async def immediate_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("src.cloud_async_stt.asyncio.sleep", immediate_sleep)
    session = Session()
    result = await _wait_for_gemini_file_active(
        session=session,
        api_key="key",
        file_info={
            "name": "files/1",
            "uri": "https://files.invalid/1",
            "state": "PROCESSING",
        },
        timeout_secs=30,
    )

    assert result["state"] == "ACTIVE"
    assert session.gets[0][0].endswith("/files/1")
    assert session.gets[0][1]["params"] == {"key": "key"}


def test_deepgram_payload_formats_speaker_words():
    payload = {
        "results": {
            "channels": [
                {
                    "alternatives": [
                        {
                            "transcript": "hello there hi back",
                            "words": [
                                {"speaker": 0, "punctuated_word": "Hello"},
                                {"speaker": 0, "punctuated_word": "there."},
                                {"speaker": 1, "punctuated_word": "Hi"},
                                {"speaker": 1, "punctuated_word": "back."},
                            ],
                        }
                    ]
                }
            ]
        }
    }

    assert deepgram_transcript_payload_to_text(payload, prefer_speaker_labels=True) == (
        "[Speaker 1]: Hello there.\n\n[Speaker 2]: Hi back."
    )


def test_openai_payload_uses_text_fallback():
    assert (
        openai_transcript_payload_to_text({"text": "plain transcript"}, prefer_speaker_labels=True)
        == "plain transcript"
    )


def test_plain_openai_result_does_not_walk_word_or_segment_arrays():
    class UnneededWords(list):
        def __iter__(self):
            raise AssertionError("plain transcripts must not scan word metadata")

    payload = {"text": "fertig", "words": UnneededWords([{}]), "segments": UnneededWords([{}])}
    assert openai_transcript_payload_to_text(payload, prefer_speaker_labels=False) == "fertig"


def test_speaker_blocks_preserve_numeric_zero_and_unlabeled_text_between_turns():
    words = [
        {"word": "Eins", "speaker": 0},
        {"word": "zwei", "speaker": "0"},
        None,
        {"text": "Ohne Label"},
        {"text": "Drei", "speaker_id": 8},
        {"text": "Vier", "speaker": 0},
    ]
    assert openai_transcript_payload_to_text({"words": words}, prefer_speaker_labels=True) == (
        "[Speaker 1]: Eins zwei\n\nOhne Label\n\n[Speaker 2]: Drei\n\n[Speaker 1]: Vier"
    )


def test_speechmatics_ignores_invalid_first_alternative_without_picking_a_lower_ranked_word():
    results = [
        {"type": "word", "alternatives": [None, {"content": "wrong"}]},
        {"type": "word", "alternatives": [{"content": "Ja"}]},
        {"type": "punctuation", "alternatives": [{"content": "!"}]},
    ]
    assert speechmatics_transcript_payload_to_text({"results": results}, prefer_speaker_labels=False) == "Ja!"


@pytest.mark.asyncio
async def test_openai_batch_requests_word_timestamps_for_local_speaker_alignment():
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"text":"hello","words":[{"word":"hello","start":0,"end":0.4}]}'

    class Session:
        fields: dict[str, object]

        def post(self, _url, **kwargs):
            data = kwargs["data"]
            self.fields = {str(field[0].get("name")): field[2] for field in data._fields}
            return Response()

    session = Session()
    payload = await transcribe_with_openai_audio_transcription(
        session=session,
        api_key="secret",
        audio_source=b"audio",
        filename="meeting.wav",
        content_type="audio/wav",
        model="gpt-4o-mini-transcribe-2025-12-15",
        language="en",
    )

    assert session.fields["response_format"] == "verbose_json"
    assert session.fields["timestamp_granularities[]"] == "word"
    assert payload["words"][0]["start"] == 0


def test_speechmatics_payload_builds_text_from_results():
    payload = {
        "results": [
            {"type": "word", "alternatives": [{"content": "Hello"}]},
            {"type": "word", "alternatives": [{"content": "world"}]},
            {"type": "punctuation", "alternatives": [{"content": "."}]},
        ]
    }

    assert speechmatics_transcript_payload_to_text(payload, prefer_speaker_labels=False) == "Hello world."


def test_speechmatics_payload_preserves_numeric_speaker_zero():
    payload = {
        "results": [
            {"type": "word", "alternatives": [{"content": "First", "speaker": 0}]},
            {"type": "word", "alternatives": [{"content": "Second", "speaker": 1}]},
        ]
    }

    assert (
        speechmatics_transcript_payload_to_text(payload, prefer_speaker_labels=True)
        == "[Speaker 1]: First\n\n[Speaker 2]: Second"
    )


def test_openrouter_short_reads_produce_one_valid_base64_value():
    class ShortReads(io.BytesIO):
        def read(self, size=-1):
            return super().read(min(size, 5))

    audio = bytes(range(255)) * 7
    with _build_openrouter_stt_json_body(
        ShortReads(audio),
        model=OPENROUTER_MAI_TRANSCRIBE_MODEL,
        audio_format="mp3",
        language="de",
    ) as body:
        payload = json.load(body)
    assert base64.b64decode(payload["input_audio"]["data"], validate=True) == audio


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limit_kind", ["audio", "json"])
async def test_openrouter_oversize_body_never_posts_and_closes_spool(monkeypatch, stream, limit_kind):
    from unittest.mock import Mock

    from src import cloud_async_stt

    spool = io.BytesIO()
    monkeypatch.setattr(cloud_async_stt.tempfile, "SpooledTemporaryFile", lambda **_kwargs: spool)
    if limit_kind == "audio":
        monkeypatch.setattr(cloud_async_stt, "OPENROUTER_STT_MAX_AUDIO_BYTES", 6)
    else:
        monkeypatch.setattr(cloud_async_stt, "OPENROUTER_STT_MAX_REQUEST_BYTES", 10)
    session = Mock()
    audio = b"1234567"
    with pytest.raises(ProviderTransportError) as caught:
        await transcribe_with_openrouter_audio_transcription(
            session=session,
            api_key="never-send",
            audio_source=io.BytesIO(audio) if stream else audio,
            filename="audio.wav" if limit_kind == "json" else "audio.mp3",
            content_type="audio/wav" if limit_kind == "json" else "audio/mpeg",
            language="de",
        )
    assert caught.value.code == "audio_limit_exceeded"
    assert caught.value.retryable is False
    assert spool.closed
    session.post.assert_not_called()


@pytest.mark.parametrize("stream", [False, True])
def test_openrouter_exact_audio_budget_is_accepted(monkeypatch, stream):
    from src import cloud_async_stt

    monkeypatch.setattr(cloud_async_stt, "OPENROUTER_STT_MAX_AUDIO_BYTES", 7)
    audio = b"1234567"
    with _build_openrouter_stt_json_body(
        io.BytesIO(audio) if stream else audio,
        model=OPENROUTER_MAI_TRANSCRIBE_MODEL,
        audio_format="mp3",
        language="de",
    ) as body:
        assert base64.b64decode(json.load(body)["input_audio"]["data"], validate=True) == audio


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_text",
    [
        '{"error":{"code":413,"message":"Payload too large: private echo"}}',
        "<html><h1>413 Request Entity Too Large</h1><p>private echo</p></html>",
    ],
)
async def test_openrouter_rejection_preserves_safe_details_without_retry_and_closes_body(response_text):
    class Response:
        status = 413

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return response_text

    class Session:
        calls = 0
        body = None
        request_bytes = 0

        def post(self, _url, **kwargs):
            self.calls += 1
            self.body = kwargs["data"]
            self.request_bytes = len(self.body.read())
            return Response()

    session = Session()
    with pytest.raises(ProviderTransportError) as caught:
        await transcribe_with_openrouter_audio_transcription(
            session=session,
            api_key="never-send",
            audio_source=b"fake-mp3",
            filename="audio.mp3",
            content_type="audio/mpeg",
            language="de",
        )
    error = caught.value
    assert error.status == 413
    assert error.reason == "request_too_large"
    assert error.request_bytes == session.request_bytes > len(b"fake-mp3")
    assert error.response_bytes == len(response_text.encode())
    assert session.calls == 1
    assert session.body.closed
    assert "private echo" not in repr(vars(error))
