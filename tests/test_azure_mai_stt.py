import asyncio
import io
import tempfile
from pathlib import Path

import pytest
from pipecat.frames.frames import CancelFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_latency import DEFAULT_TTFS_P99
from pipecat.services.stt_service import STTService

from src.azure_mai_stt import (
    AzureMaiTranscribeSTTService,
    _pcm_stream_to_mp3,
    azure_mai_content_type,
    azure_mai_language_locales,
    azure_mai_model,
    azure_mai_phrase_list,
    azure_mai_region,
    azure_mai_transcribe_style,
    azure_mai_transcript_payload_to_text,
    build_azure_mai_definition,
    prepared_azure_mai_audio_file,
    transcribe_azure_mai_file,
    transcribe_with_azure_mai,
    validate_azure_mai_region,
)
from src.config import Config
from src.core.provider_audio_formats import ProviderAudioCapabilityError
from src.core.provider_errors import ProviderTransportError, provider_user_error
from src.pipeline import ScriberPipeline
from src.runtime.capture_time_encoder import CaptureTimeEncoderError, CaptureTimeFfmpegEncoder
from src.runtime.ffmpeg_commands import mp3_encode_pcm_pipe_args
from src.runtime.media_tools import find_media_tool


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["MAI-Transcribe-2", "MAI-Transcribe-2.5"])
async def test_native_diarization_rejection_reopens_file_for_one_clean_fallback(tmp_path, model):
    audio = tmp_path / "podcast.mp3"
    audio.write_bytes(b"complete audio")
    definitions = []
    handles = []

    async def transport(**kwargs):
        handle = kwargs["audio_source"]
        handles.append(handle)
        assert handle.read() == b"complete audio"
        handle.close()  # aiohttp closes each multipart file after uploading it.
        definitions.append(kwargs["definition"])
        if len(definitions) == 1:
            return (
                503,
                'MAI service returned an error: ServiceUnavailable - {"error":{"code":"diarization_unavailable"}}',
            )
        return 200, '{"combinedPhrases":[{"text":"Complete clean transcript."}]}'

    payload = await transcribe_azure_mai_file(
        audio_path=audio,
        session=object(),
        speech_key="test",
        region="northeurope",
        content_type="audio/mpeg",
        language="de",
        model=model,
        diarize=True,
        raw_transport=transport,
    )
    assert len(definitions) == 2
    assert definitions[0]["diarization"] == {"enabled": True}
    assert definitions[0]["enhancedMode"]["modelOptions"] == {"timestamps": "word", "transcribeStyle": "clean"}
    assert "diarization" not in definitions[1]
    assert definitions[1]["enhancedMode"]["modelOptions"]["transcribeStyle"] == "clean"
    assert handles[0] is not handles[1]
    assert all(handle.closed for handle in handles)
    assert payload["_scriberDiarizationFallback"] == "diarization_unavailable"
    assert azure_mai_transcript_payload_to_text(payload) == "Complete clean transcript."


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body", [(408, "{}"), (503, '{"error":{"code":"ServiceUnavailable"}}')])
async def test_azure_file_does_not_replay_other_rejections(tmp_path, status, body):
    audio = tmp_path / "podcast.mp3"
    audio.write_bytes(b"audio")
    calls = 0

    async def transport(**kwargs):
        nonlocal calls
        calls += 1
        return status, body

    with pytest.raises(ProviderTransportError):
        await transcribe_azure_mai_file(
            audio_path=audio,
            session=object(),
            speech_key="test",
            region="northeurope",
            content_type="audio/mpeg",
            language="de",
            model="MAI-Transcribe-2",
            diarize=True,
            raw_transport=transport,
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_failed_text_recovery_never_uploads_a_third_time(tmp_path):
    audio = tmp_path / "podcast.mp3"
    audio.write_bytes(b"audio")
    calls = 0

    async def transport(**kwargs):
        nonlocal calls
        calls += 1
        return 503, '{"error":{"code":"diarization_unavailable"}}'

    with pytest.raises(ProviderTransportError):
        await transcribe_azure_mai_file(
            audio_path=audio,
            session=object(),
            speech_key="test",
            region="northeurope",
            content_type="audio/mpeg",
            language="de",
            model="MAI-Transcribe-2",
            diarize=True,
            raw_transport=transport,
        )
    assert calls == 2


def test_azure_mai_region_defaults_to_northeurope():
    assert azure_mai_region("") == "northeurope"
    assert azure_mai_region(None) == "northeurope"
    assert azure_mai_region("NorthEurope") == "northeurope"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "MAI service returned an error: ServiceUnavailable - "])
async def test_azure_diarization_rejection_preserves_safe_cause(prefix):
    async def transport(**kwargs):
        return 503, prefix + '{"error":{"code":"diarization_unavailable","message":"private transcript details"}}'

    with pytest.raises(ProviderTransportError) as caught:
        await transcribe_with_azure_mai(
            session=object(),
            speech_key="test",
            region="northeurope",
            audio_source=b"audio",
            filename="audio.mp3",
            content_type="audio/mpeg",
            language="de",
            raw_transport=transport,
        )
    error = caught.value
    assert error.status == 503
    assert error.code == "diarization_unavailable"
    assert "private" not in str(error)
    message = provider_user_error("azure_mai", error).message
    assert "speaker diarization" in message
    assert "503" in message
    assert "private" not in message


def test_azure_server_timeout_has_specific_user_message():
    error = ProviderTransportError(provider="azure_mai", operation="transcription", status=408)
    message = provider_user_error("azure_mai", error).message
    assert "408" in message
    assert "timed out while processing" in message


@pytest.mark.asyncio
async def test_azure_wrapped_invalid_audio_preserves_only_safe_code():
    async def transport(**kwargs):
        return (
            400,
            'MAI service returned an error: BadRequest - {"error":{"code":"invalid_audio","message":"private audio details"}}',
        )

    with pytest.raises(ProviderTransportError) as caught:
        await transcribe_with_azure_mai(
            session=object(),
            speech_key="test",
            region="northeurope",
            audio_source=b"audio",
            filename="audio.mp3",
            content_type="audio/mpeg",
            language="de",
            raw_transport=transport,
        )
    assert caught.value.status == 400
    assert caught.value.code == "unsupported_audio"
    assert "private" not in str(caught.value)


def test_azure_mai_service_initializes_complete_pipecat_1_5_settings():
    service = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
        language="auto",
    )

    assert service._settings.model == "MAI-Transcribe-2.5"
    assert service._settings.language is None
    assert service._ttfs_p99_latency == DEFAULT_TTFS_P99
    assert service.service_metadata_frame().ttfs_p99_latency == DEFAULT_TTFS_P99


def test_azure_mai_capture_time_candidate_defaults_off(monkeypatch):
    monkeypatch.delenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", raising=False)

    service = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
    )

    assert service._capture_encoder_enabled is False


def test_azure_mai_capture_time_candidate_is_frozen_per_service(monkeypatch):
    monkeypatch.setenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", "0")
    service = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
    )
    monkeypatch.setenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", "1")

    service._offer_capture_encoded_frame(b"\0\0")

    assert service._capture_encoder_enabled is False
    assert service._capture_encoder is None


@pytest.mark.parametrize("model", ["MAI-Transcribe-2", "MAI-Transcribe-2.5"])
def test_azure_mai_validates_regions_for_the_selected_model(model):
    assert validate_azure_mai_region("northeurope", model=model) == "northeurope"
    assert validate_azure_mai_region("southeastasia", model=model) == "southeastasia"
    assert validate_azure_mai_region("WestEurope", model=model) == "westeurope"
    with pytest.raises(ValueError, match="not supported.*northeurope"):
        validate_azure_mai_region("germanywestcentral", model=model)
    with pytest.raises(ValueError, match="not supported"):
        validate_azure_mai_region("westeurope", model="mai-transcribe-1.5")


def test_build_azure_mai_definition_sets_model_and_optional_locale():
    assert build_azure_mai_definition("auto", custom_vocab="") == {
        "enhancedMode": {
            "enabled": True,
            "model": "MAI-Transcribe-2.5",
            "modelOptions": {"transcribeStyle": "clean"},
        }
    }
    assert build_azure_mai_definition("de", custom_vocab="") == {
        "enhancedMode": {
            "enabled": True,
            "model": "MAI-Transcribe-2.5",
            "modelOptions": {"transcribeStyle": "clean"},
        },
        "locales": ["de"],
    }


def test_azure_mai_model_can_be_overridden(monkeypatch):
    assert azure_mai_model("") == "MAI-Transcribe-2.5"

    monkeypatch.setattr("src.azure_mai_stt.Config.AZURE_MAI_MODEL", "mai-transcribe-1")
    assert build_azure_mai_definition("en", custom_vocab="")["enhancedMode"]["model"] == "mai-transcribe-1"
    assert (
        build_azure_mai_definition("en", model="custom-model", custom_vocab="")["enhancedMode"]["model"]
        == "custom-model"
    )


def test_azure_mai_phrase_list_uses_custom_vocab_for_transcribe_2():
    assert azure_mai_phrase_list("Contoso, Jessie, , Rehaan") == ["Contoso", "Jessie", "Rehaan"]

    definition = build_azure_mai_definition("en", custom_vocab="Contoso, Jessie")
    assert definition["phraseList"] == {"phrases": ["Contoso", "Jessie"]}

    legacy_definition = build_azure_mai_definition(
        "en",
        model="mai-transcribe-1.5",
        custom_vocab="Contoso, Jessie",
    )
    assert legacy_definition["phraseList"] == {"phrases": ["Contoso", "Jessie"]}

    old_model_definition = build_azure_mai_definition(
        "en",
        model="mai-transcribe-1",
        custom_vocab="Contoso, Jessie",
    )
    assert "phraseList" not in old_model_definition


@pytest.mark.parametrize("model", ["MAI-Transcribe-2", "MAI-Transcribe-2.5"])
def test_azure_mai_requests_native_speakers_and_word_timestamps(model):
    definition = build_azure_mai_definition("de", model=model, custom_vocab="Scriber", diarize=True)
    assert definition["enhancedMode"]["model"] == model
    assert definition["diarization"] == {"enabled": True}
    assert definition["enhancedMode"]["modelOptions"]["timestamps"] == "word"
    assert definition["phraseList"] == {"phrases": ["Scriber"]}
    assert definition["enhancedMode"]["modelOptions"]["transcribeStyle"] == "clean"


def test_azure_mai_two_live_defaults_to_clean_without_diarization():
    definition = build_azure_mai_definition("de", model="MAI-Transcribe-2", custom_vocab="")
    assert definition["enhancedMode"]["modelOptions"] == {"transcribeStyle": "clean"}
    assert "diarization" not in definition


@pytest.mark.parametrize("model,diarize", [("MAI-Transcribe-2", False), ("mai-transcribe-1.5", True)])
def test_azure_mai_preserves_live_and_legacy_requests(model, diarize):
    definition = build_azure_mai_definition("de", model=model, custom_vocab="", diarize=diarize)
    assert "diarization" not in definition
    assert "timestamps" not in definition["enhancedMode"].get("modelOptions", {})


def test_azure_mai_verbatim_style_is_explicit_and_model_locked():
    definition = build_azure_mai_definition(
        "de",
        model="mai-transcribe-1.5",
        custom_vocab="",
        transcribe_style="verbatim",
    )

    assert definition["enhancedMode"]["transcribeStyle"] == "verbatim"
    assert azure_mai_transcribe_style(" VERBATIM ", model="mai-transcribe-1.5") == "verbatim"
    with pytest.raises(ValueError, match="Unsupported Azure MAI transcribeStyle"):
        build_azure_mai_definition("de", transcribe_style="readability")
    with pytest.raises(ValueError, match="requires mai-transcribe-1.5"):
        build_azure_mai_definition(
            "de",
            model="mai-transcribe-1",
            transcribe_style="verbatim",
        )


@pytest.mark.asyncio
async def test_azure_mai_request_uses_explicit_frozen_model_vocab_and_style(monkeypatch):
    monkeypatch.setattr(Config, "AZURE_MAI_MODEL", "changed-after-route-freeze")
    monkeypatch.setattr(Config, "CUSTOM_VOCAB", "Changed term")

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"combinedPhrases":[{"text":"done"}]}'

    class Session:
        def __init__(self):
            self.posts = []

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            return Response()

    session = Session()
    payload = await transcribe_with_azure_mai(
        session=session,
        speech_key="key",
        region="northeurope",
        audio_source=b"audio",
        filename="audio.mp3",
        content_type="audio/mpeg",
        language="de-DE",
        model="MAI-Transcribe-2",
        custom_vocab="Frozen term",
        transcribe_style="verbatim",
    )

    fields = {str(field[0].get("name")): field[2] for field in session.posts[0][1]["data"]._fields}
    assert payload["combinedPhrases"][0]["text"] == "done"
    assert '"model": "MAI-Transcribe-2"' in fields["definition"]
    assert '"phrases": ["Frozen term"]' in fields["definition"]
    assert '"transcribeStyle": "verbatim"' in fields["definition"]


@pytest.mark.asyncio
async def test_azure_mai_live_service_sends_clean_at_transport_boundary():
    async def transport(**kwargs):
        definition = kwargs["definition"]
        assert definition["enhancedMode"]["modelOptions"] == {"transcribeStyle": "clean"}
        assert "diarization" not in definition
        return 200, '{"combinedPhrases":[{"text":"Clean output."}]}'

    service = AzureMaiTranscribeSTTService(
        speech_key="test", region="northeurope", language="de", model="MAI-Transcribe-2", raw_transport=transport
    )
    assert await service._transcribe_mp3(b"mp3") == "Clean output."


@pytest.mark.asyncio
async def test_azure_mai_raw_transport_marks_completion_before_json_parse(monkeypatch):
    events: list[str] = []

    async def raw_transport(**kwargs):
        events.append("transport_complete")
        assert kwargs["filename"] == "audio.mp3"
        assert kwargs["content_type"] == "audio/mpeg"
        assert kwargs["definition"]["enhancedMode"]["model"] == "MAI-Transcribe-2"
        return 200, '{"combinedPhrases":[{"text":"done"}]}'

    original_loads = __import__("json").loads

    def observed_loads(raw):
        events.append("json_parse")
        return original_loads(raw)

    monkeypatch.setattr("src.azure_mai_stt.json.loads", observed_loads)
    payload = await transcribe_with_azure_mai(
        session=object(),
        speech_key="benchmark-only-key",
        region="northeurope",
        audio_source=b"mp3",
        filename="audio.mp3",
        content_type="audio/mpeg",
        language="de-DE",
        model="MAI-Transcribe-2",
        raw_transport=raw_transport,
        on_response_complete=lambda: events.append("response_complete_marker"),
    )

    assert payload["combinedPhrases"][0]["text"] == "done"
    assert events == [
        "transport_complete",
        "response_complete_marker",
        "json_parse",
    ]


def test_pipeline_wires_local_azure_transport_without_cloud_credential(monkeypatch):
    async def raw_transport(**_kwargs):
        return 200, '{"combinedPhrases":[{"text":"done"}]}'

    def marker():
        return None

    def audio_marker(_name):
        return None

    monkeypatch.setattr(
        Config,
        "AZURE_MAI_SPEECH_KEY",
        "configured-secret-must-not-reach-local-replay",
    )
    pipeline = ScriberPipeline(
        service_name="azure_mai",
        azure_mai_raw_transport=raw_transport,
        on_provider_response_complete=marker,
        on_audio_start_marker=audio_marker,
    )

    service = pipeline._create_stt_service(object())

    assert isinstance(service, AzureMaiTranscribeSTTService)
    assert service._speech_key == "local-replay"
    assert service._raw_transport is raw_transport
    assert service._on_response_complete is marker
    assert service._on_encoder_marker is audio_marker


def test_pipeline_azure_live_fails_closed_for_unknown_model(monkeypatch):
    monkeypatch.setattr(Config, "AZURE_MAI_SPEECH_KEY", "configured")
    monkeypatch.setattr(Config, "AZURE_MAI_MODEL", "unknown-model")
    pipeline = ScriberPipeline(service_name="azure_mai")

    with pytest.raises(ProviderAudioCapabilityError):
        pipeline._create_stt_service(object())


def test_azure_mai_transcript_payload_to_text_prefers_combined_phrases():
    payload = {
        "combinedPhrases": [{"text": "Hello world"}],
        "phrases": [{"text": "fallback"}],
    }

    assert azure_mai_transcript_payload_to_text(payload) == "Hello world"


def test_azure_mai_transcript_payload_to_text_falls_back_to_phrases():
    assert azure_mai_transcript_payload_to_text({"phrases": [{"text": "Hello"}, {"displayText": "world"}]}) == (
        "Hello world"
    )


def test_azure_mai_content_type_by_extension():
    assert azure_mai_content_type(Path("audio.wav")) == "audio/wav"
    assert azure_mai_content_type(Path("audio.flac")) == "audio/flac"
    assert azure_mai_content_type(Path("audio.webm")) == "audio/mpeg"


def test_azure_mai_language_locales_skips_auto():
    assert azure_mai_language_locales("auto") == []
    assert azure_mai_language_locales("en") == ["en"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [".webm", ".wav", ".flac"])
async def test_prepared_azure_mai_audio_file_transcodes_non_mp3_input_to_encoded_mp3(
    monkeypatch,
    tmp_path,
    suffix,
):
    source = tmp_path / f"source{suffix}"
    source.write_bytes(b"source")

    async def fake_transcode(source_path: Path, target_path: Path):
        assert source_path == source
        assert target_path.suffix == ".mp3"
        target_path.write_bytes(b"mp3")
        return target_path

    monkeypatch.setattr("src.azure_mai_stt._transcode_to_mp3", fake_transcode)

    async with prepared_azure_mai_audio_file(source) as prepared:
        assert prepared.suffix == ".mp3"
        assert azure_mai_content_type(prepared) == "audio/mpeg"
        assert prepared.exists()

    assert not prepared.exists()


@pytest.mark.asyncio
async def test_prepared_azure_mai_audio_file_keeps_existing_mp3(monkeypatch, tmp_path):
    source = tmp_path / "source.mp3"
    source.write_bytes(b"mp3")

    async def fail_transcode(source_path: Path, target_path: Path):
        raise AssertionError("existing mp3 should not be transcoded")

    monkeypatch.setattr("src.azure_mai_stt._transcode_to_mp3", fail_transcode)

    async with prepared_azure_mai_audio_file(source) as prepared:
        assert prepared == source
        assert azure_mai_content_type(prepared) == "audio/mpeg"
        assert prepared.exists()

    assert source.exists()


@pytest.mark.asyncio
async def test_azure_mai_live_buffer_uploads_mp3_not_wav(monkeypatch):
    captured = {}

    async def fake_pcm_to_mp3(audio_bytes: bytes, sample_rate: int, channels: int) -> bytes:
        assert audio_bytes == b"\x01\x02"
        assert sample_rate == 16000
        assert channels == 1
        return b"mp3-bytes"

    async def fake_transcribe_with_azure_mai(**kwargs):
        captured.update(kwargs)
        return {"combinedPhrases": [{"text": "hello"}]}

    monkeypatch.setattr("src.azure_mai_stt._pcm_to_mp3", fake_pcm_to_mp3)
    monkeypatch.setattr("src.azure_mai_stt.transcribe_with_azure_mai", fake_transcribe_with_azure_mai)

    processor = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
        language="de",
    )

    assert isinstance(processor, STTService)

    text = await processor._transcribe_bytes(b"\x01\x02")

    assert text == "hello"
    assert captured["audio_source"] == b"mp3-bytes"
    assert captured["filename"] == "audio.mp3"
    assert captured["content_type"] == "audio/mpeg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "rollover", "offset", "buffered"),
    [(32_000, False, 0, True), (2_097_153, False, 0, False), (128, True, 0, False), (128, False, 3, False)],
)
async def test_live_mai_upload_only_inlines_small_rewound_memory_spools(size, rollover, offset, buffered):
    import aiohttp

    expected = b"abc" + bytes(size - 3)
    responses = []

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"combinedPhrases":[{"text":"done"}]}'

    class Session:
        timeout = aiohttp.ClientTimeout(total=None, connect=8.0, sock_connect=5.0)

        def post(self, _url, *, data, timeout, **_kwargs):
            audio = next(field[2] for field in data._fields if field[0].get("name") == "audio")
            assert isinstance(audio, bytes) is buffered
            if buffered:
                assert data().size > len(audio)
            responses.append((audio if buffered else audio.read(), timeout))
            return Response()

    service = AzureMaiTranscribeSTTService(speech_key="test", region="northeurope", session=Session())
    service._audio_preparation_implementation = "capture_time_ffmpeg_mp3_v1"
    with tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024) as source:
        source.write(expected)
        if rollover:
            source.rollover()
        source.seek(offset)
        assert await service._transcribe_mp3(source) == "done"
        assert not source.closed
    assert len(responses) == 1
    body, timeout = responses[0]
    assert body == expected[offset:]
    assert (timeout.total, timeout.connect, timeout.sock_connect) == (900.0, 8.0, 5.0)


@pytest.mark.asyncio
async def test_azure_mai_flush_uses_capture_time_mp3_without_post_stop_encode(
    monkeypatch,
):
    monkeypatch.setenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", "1")

    class CaptureEncoder:
        async def finish(self):
            return io.BytesIO(b"capture-time-mp3")

    async def fail_post_stop_encode(*_args, **_kwargs):
        raise AssertionError("capture-time candidate should avoid post-Stop encode")

    uploaded = []

    async def capture_upload(source):
        uploaded.append(source.read())
        return "done"

    async def capture_push(*_args, **_kwargs):
        return None

    markers = []
    monkeypatch.setattr(
        "src.azure_mai_stt._pcm_stream_to_mp3",
        fail_post_stop_encode,
    )
    processor = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
        language="de",
        on_encoder_marker=markers.append,
    )
    processor._buffer.write(b"\0\0" * 160)
    processor._buffer_size = 320
    processor._capture_encoder = CaptureEncoder()
    processor._transcribe_mp3 = capture_upload
    processor.push_frame = capture_push

    await processor._flush_transcription(None)

    assert uploaded == [b"capture-time-mp3"]
    assert markers == ["encoder_tail_started", "encoder_tail_completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capture_enabled", "expected_implementation"),
    [
        (False, "post_stop_ffmpeg_mp3_v1"),
        (True, "capture_time_ffmpeg_mp3_v1"),
    ],
)
async def test_azure_mai_raw_transport_receives_actual_preparation(
    monkeypatch,
    capture_enabled,
    expected_implementation,
):
    captured = {}

    async def raw_transport(**kwargs):
        captured.update(kwargs)
        return 200, '{"combinedPhrases":[{"text":"done"}]}'

    async def fallback_encode(*_args, **_kwargs):
        return io.BytesIO(b"post-stop-mp3")

    class CaptureEncoder:
        async def finish(self):
            return io.BytesIO(b"capture-time-mp3")

    monkeypatch.setattr(
        "src.azure_mai_stt._pcm_stream_to_mp3",
        fallback_encode,
    )
    processor = AzureMaiTranscribeSTTService(
        speech_key="local-replay",
        region="northeurope",
        language="en-US",
        session=object(),
        raw_transport=raw_transport,
        capture_time_mp3_enabled=capture_enabled,
    )
    processor._buffer.write(b"\0\0" * 160)
    processor._buffer_size = 320
    if capture_enabled:
        processor._capture_encoder = CaptureEncoder()

    async def capture_push(*_args, **_kwargs):
        return None

    processor.push_frame = capture_push
    await processor._flush_transcription(None)

    assert captured["audio_preparation_implementation"] == (expected_implementation)


@pytest.mark.asyncio
async def test_azure_mai_capture_time_failure_falls_back_before_single_upload(
    monkeypatch,
):
    monkeypatch.setenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", "1")

    class FailedCaptureEncoder:
        async def finish(self):
            raise CaptureTimeEncoderError("boundedQueueOverflow")

    fallback_calls = 0

    async def fallback_encode(*_args, **_kwargs):
        nonlocal fallback_calls
        fallback_calls += 1
        return io.BytesIO(b"fallback-mp3")

    uploaded = []

    async def capture_upload(source):
        uploaded.append(source.read())
        return "done"

    async def capture_push(*_args, **_kwargs):
        return None

    monkeypatch.setattr("src.azure_mai_stt._pcm_stream_to_mp3", fallback_encode)
    processor = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
        language="de",
    )
    processor._buffer.write(b"\0\0" * 160)
    processor._buffer_size = 320
    processor._capture_encoder = FailedCaptureEncoder()
    processor._transcribe_mp3 = capture_upload
    processor.push_frame = capture_push

    await processor._flush_transcription(None)

    assert fallback_calls == 1
    assert uploaded == [b"fallback-mp3"]


@pytest.mark.asyncio
async def test_azure_mai_cancel_aborts_encoder_without_provider_request(monkeypatch):
    class CaptureEncoder:
        def __init__(self):
            self.aborted = False

        async def abort(self):
            self.aborted = True

    async def base_process_frame(*_args, **_kwargs):
        return None

    async def fail_flush(*_args, **_kwargs):
        raise AssertionError("CancelFrame must not begin a provider request")

    pushed = []

    async def capture_push(frame, direction):
        pushed.append((frame, direction))

    monkeypatch.setattr(
        "src.azure_mai_stt.AIService.process_frame",
        base_process_frame,
    )
    processor = AzureMaiTranscribeSTTService(
        speech_key="key",
        region="northeurope",
    )
    encoder = CaptureEncoder()
    processor._capture_encoder = encoder
    processor._buffer.write(b"\0\0" * 160)
    processor._buffer_size = 320
    processor._flush_transcription = fail_flush
    processor.push_frame = capture_push
    terminal = CancelFrame()

    await processor.process_frame(terminal, FrameDirection.DOWNSTREAM)

    assert encoder.aborted is True
    assert processor._buffer_size == 0
    assert pushed == [(terminal, FrameDirection.DOWNSTREAM)]


@pytest.mark.asyncio
@pytest.mark.parametrize("duration_seconds", [5, 15, 30, 60])
async def test_azure_mai_capture_time_mp3_matches_post_stop_control(
    duration_seconds,
):
    ffmpeg = find_media_tool("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is unavailable")
    pcm = b"\0\0" * (16_000 * duration_seconds)
    baseline_stream = await _pcm_stream_to_mp3(
        io.BytesIO(pcm),
        sample_rate=16_000,
        channels=1,
    )
    try:
        baseline = baseline_stream.read()
    finally:
        baseline_stream.close()

    encoder = CaptureTimeFfmpegEncoder(
        mp3_encode_pcm_pipe_args(
            ffmpeg,
            input_sample_rate=16_000,
            input_channels=1,
            bitrate="64k",
        ),
        sample_rate=16_000,
        channels=1,
    )
    for offset in range(0, len(pcm), 32 * 1024):
        assert encoder.offer(
            pcm[offset : offset + 32 * 1024],
            sample_rate=16_000,
            channels=1,
        )
        await asyncio.sleep(0)
    candidate_stream = await encoder.finish()
    try:
        candidate = candidate_stream.read()
    finally:
        candidate_stream.close()

    assert candidate == baseline


@pytest.mark.asyncio
async def test_azure_mai_retries_pre_connect_client_connector_error_after_clearing_dns_cache(monkeypatch):
    import aiohttp

    monkeypatch.setattr("src.azure_mai_stt._AZURE_MAI_PRE_CONNECT_RETRY_DELAYS", (0.0, 0.0))

    cleared: list[tuple[str | None, int | None]] = []
    seen_payloads: list[bytes] = []

    class Connector:
        def clear_dns_cache(self, host=None, port=None):
            cleared.append((host, port))

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return '{"combinedPhrases":[{"text":"Recovered after connect retry."}]}'

    class Session:
        def __init__(self):
            self.connector = Connector()
            self.calls = 0

        def post(self, _url, **kwargs):
            self.calls += 1
            data = kwargs["data"]
            audio_field = next(field[2] for field in data._fields if field[0].get("name") == "audio")
            seen_payloads.append(audio_field.read())
            if self.calls == 1:
                # Simulate aiohttp closing payload on failed connect before raising.
                audio_field.close()
                conn_key = aiohttp.client_reqrep.ConnectionKey(
                    host="northeurope.api.cognitive.microsoft.com",
                    port=443,
                    is_ssl=True,
                    ssl=True,
                    proxy=None,
                    proxy_auth=None,
                    proxy_headers_hash=None,
                )
                raise aiohttp.ClientConnectorError(conn_key, OSError(10054, "connection reset"))
            return Response()

    source = io.BytesIO(b"mp3-stream-bytes")
    session = Session()
    payload = await transcribe_with_azure_mai(
        session=session,
        speech_key="key",
        region="northeurope",
        audio_source=source,
        filename="audio.mp3",
        content_type="audio/mpeg",
        language="de-DE",
        model="MAI-Transcribe-2",
    )

    assert payload["combinedPhrases"][0]["text"] == "Recovered after connect retry."
    assert session.calls == 2
    assert cleared == [("northeurope.api.cognitive.microsoft.com", 443)]
    assert seen_payloads == [b"mp3-stream-bytes", b"mp3-stream-bytes"]
    assert not source.closed


@pytest.mark.asyncio
async def test_azure_mai_does_not_retry_certificate_or_post_send_disconnect_errors(monkeypatch):
    import aiohttp

    monkeypatch.setattr("src.azure_mai_stt._AZURE_MAI_PRE_CONNECT_RETRY_DELAYS", (0.0, 0.0))

    conn_key = aiohttp.client_reqrep.ConnectionKey(
        host="northeurope.api.cognitive.microsoft.com",
        port=443,
        is_ssl=True,
        ssl=True,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
    )

    for exc in (
        aiohttp.ClientConnectorCertificateError(conn_key, ValueError("cert mismatch")),
        aiohttp.ServerDisconnectedError("closed after send"),
    ):
        calls = 0

        async def transport(*, _error: Exception = exc, **_kwargs):
            nonlocal calls
            calls += 1
            raise _error

        with pytest.raises(type(exc)):
            await transcribe_with_azure_mai(
                session=object(),
                speech_key="key",
                region="northeurope",
                audio_source=b"audio",
                filename="audio.mp3",
                content_type="audio/mpeg",
                language="de-DE",
                model="MAI-Transcribe-2",
                raw_transport=transport,
            )
        assert calls == 1


def test_live_mic_provider_failure_deduplicates_circuit_breaker_counts_per_session():
    from src.core.provider_circuit_breaker import CircuitState, ProviderCircuitBreaker
    from src.runtime.provider_router import ProviderRouter
    from src.web_api import ScriberWebController

    controller = ScriberWebController.__new__(ScriberWebController)
    breaker = ProviderCircuitBreaker(failure_threshold=3, cooldown_seconds=30.0)
    controller._provider_breaker = breaker
    controller._provider_router = ProviderRouter(
        default_provider_getter=lambda: "azure_mai",
        breaker=breaker,
    )
    controller._live_mic_provider_failure_recorded = set()

    # Two failed live sessions each reporting via both pipeline_error and stop_listening
    # must count as 2 failures (circuit stays CLOSED), not 4 (premature OPEN).
    controller._record_live_mic_provider_failure("sess-1", "azure_mai", "Could not connect to STT service.")
    controller._record_live_mic_provider_failure("sess-1", "azure_mai", "Could not connect to STT service.")
    assert breaker.snapshot("azure_mai").consecutive_failures == 1
    assert breaker.snapshot("azure_mai").state == CircuitState.CLOSED

    controller._record_live_mic_provider_failure("sess-2", "azure_mai", "Could not connect to STT service.")
    controller._record_live_mic_provider_failure("sess-2", "azure_mai", "Could not connect to STT service.")
    assert breaker.snapshot("azure_mai").consecutive_failures == 2
    assert breaker.snapshot("azure_mai").state == CircuitState.CLOSED

    controller._record_live_mic_provider_failure("sess-3", "azure_mai", "Could not connect to STT service.")
    assert breaker.snapshot("azure_mai").consecutive_failures == 3
    assert breaker.snapshot("azure_mai").state == CircuitState.OPEN
