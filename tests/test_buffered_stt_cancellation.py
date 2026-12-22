import asyncio
import contextlib
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    StopFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection

from src.assemblyai_async_stt import AssemblyAIUniversal35ProAsyncProcessor
from src.cloud_async_stt import DeepgramAsyncProcessor, SpeechmaticsAsyncProcessor
from src.mistral_stt import MistralAsyncProcessor
from src.modulate_stt import ModulateAsyncProcessor
from src.pipeline import SonioxAsyncProcessor
from src.runtime import audio_spool
from src.smallest_stt import SmallestAsyncProcessor


@pytest.mark.parametrize(
    "processor_type,options,transcribe_attribute",
    [
        (AssemblyAIUniversal35ProAsyncProcessor, {}, "_transcribe_wav"),
        (SpeechmaticsAsyncProcessor, {"language": "de"}, "_transcribe_wav"),
        (MistralAsyncProcessor, {"model": "voxtral-mini-2602"}, "_transcribe_wav"),
        (ModulateAsyncProcessor, {}, "_transcribe_wav"),
        (SmallestAsyncProcessor, {}, "_transcribe_wav"),
        (SonioxAsyncProcessor, {}, "_transcribe_async"),
    ],
    ids=["assemblyai", "shared-cloud", "mistral", "modulate", "smallest", "soniox"],
)
@pytest.mark.parametrize("terminal_type", [CancelFrame, EndFrame, StopFrame])
@pytest.mark.asyncio
async def test_buffered_upload_requires_normal_stop(processor_type, options, transcribe_attribute, terminal_type):
    progress = Mock()
    processor = processor_type(api_key="test-key", session=object(), on_progress=progress, **options)
    processor.push_frame = AsyncMock()
    original_buffer = processor._buffer
    wav_provider = processor_type is not SonioxAsyncProcessor
    audio_type = AudioRawFrame if wav_provider and terminal_type is EndFrame else InputAudioRawFrame
    rate, channels = (24_000, 2) if wav_provider and terminal_type is StopFrame else (16_000, 1)
    pcm = b"\x01\x02" * (rate * channels * 5)
    uploaded = []

    async def transcribe(wav_source=None, *, audio_stream=None, audio_size=None):
        if audio_stream is not None:
            uploaded.append(audio_stream.read(audio_size))
        else:
            assert wav_source is original_buffer
            with wave.open(wav_source, "rb") as reader:
                assert reader.getframerate() == rate
                assert reader.getnchannels() == channels
                assert reader.getnframes() == rate * 5
                uploaded.append(reader.readframes(reader.getnframes()))
        return "Final transcript."

    setattr(processor, transcribe_attribute, transcribe)
    terminal = terminal_type()
    direction = FrameDirection.DOWNSTREAM
    try:
        await processor.process_frame(audio_type(audio=pcm, sample_rate=rate, num_channels=channels), direction)
        await processor.process_frame(terminal, direction)
        assert original_buffer.closed and processor._buffer is not original_buffer
        assert processor._buffer.tell() == (44 if wav_provider else 0)
        # A repeated stop must not recover or resubmit the discarded recording.
        await processor.process_frame(EndFrame(), direction)
        frames = [call.args[0] for call in processor.push_frame.call_args_list]
        assert original_buffer.closed and processor._buffer_size == 0
        assert sum(frame is terminal for frame in frames) == 1
        assert not any(isinstance(frame, ErrorFrame) for frame in frames)
        finals = [frame for frame in frames if isinstance(frame, TranscriptionFrame)]
        if terminal_type is CancelFrame:
            assert uploaded == [], "Cancel must discard captured audio before any provider upload"
            assert finals == []
            progress.assert_not_called()
        else:
            assert uploaded == [pcm]
            assert [frame.text for frame in finals] == ["Final transcript."]
            assert finals[0].finalized is (processor_type is ModulateAsyncProcessor)
    finally:
        processor._buffer.close()


@pytest.mark.asyncio
async def test_cancellation_during_disk_finalization_waits_for_the_writer_before_closing(monkeypatch):
    processor = SpeechmaticsAsyncProcessor(api_key="test-key", language="de")
    processor.push_frame = AsyncMock()
    processor._transcribe_wav = AsyncMock()
    original = processor._buffer
    original.rollover()
    entered, release = threading.Event(), threading.Event()
    finalize = audio_spool.pcm_stream_to_wav

    def paused_write(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return finalize(*args, **kwargs)

    monkeypatch.setattr(audio_spool, "pcm_stream_to_wav", paused_write)
    direction = FrameDirection.DOWNSTREAM
    await processor.process_frame(InputAudioRawFrame(audio=bytes(320), sample_rate=16000, num_channels=1), direction)
    stop = asyncio.create_task(processor.process_frame(StopFrame(), direction))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        stop.cancel()
        await asyncio.sleep(0)
        assert not stop.done() and not original.closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await stop
        assert original.closed and processor._buffer_size == 0
        processor._transcribe_wav.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(stop, return_exceptions=True)
        processor._buffer.close()


@pytest.mark.asyncio
async def test_silent_stop_drops_audio_and_releases_the_lease_once_before_forwarding():
    progress = Mock()
    processor = SpeechmaticsAsyncProcessor(api_key="test-key", language="de", on_progress=progress)
    processor.push_frame = AsyncMock()
    processor._transcribe_wav = AsyncMock()
    artifact = Mock(open_async=AsyncMock(), release_async=AsyncMock())
    assert processor.adopt_capture_wav_artifact(artifact)
    direction = FrameDirection.DOWNSTREAM
    try:
        await processor.process_frame(
            InputAudioRawFrame(audio=bytes(320), sample_rate=16000, num_channels=1), direction
        )
        processor._skip_terminal_transcription = True
        terminal = StopFrame()
        with patch.object(processor, "_reset_buffer", wraps=processor._reset_buffer) as reset:
            await processor.process_frame(terminal, direction)
            reset.assert_called_once()
        assert processor._buffer_size == 0
        assert [call.args[0] for call in processor.push_frame.call_args_list][1:] == [terminal]
        artifact.open_async.assert_not_awaited()
        artifact.release_async.assert_awaited_once()
        processor._transcribe_wav.assert_not_awaited()
        progress.assert_not_called()
    finally:
        processor._buffer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("prepared_bytes", "submitted"), [(48, True), (49, False)])
async def test_modulate_limits_the_uploaded_file_and_not_the_raw_recording(monkeypatch, prepared_bytes, submitted):
    monkeypatch.setattr("src.modulate_stt.MODULATE_BATCH_MAX_BYTES", 48)

    @contextlib.asynccontextmanager
    async def prepare(source, **_kwargs):
        yield source, SimpleNamespace(byte_length=prepared_bytes, path=Path("audio.mp3"), content_type="audio/mpeg")

    submit = AsyncMock(return_value={"text": "OK"})
    monkeypatch.setattr("src.modulate_stt.prepare_provider_wav_stream", prepare)
    monkeypatch.setattr("src.modulate_stt.transcribe_with_modulate_multilingual", submit)
    monkeypatch.setattr("src.modulate_stt.modulate_transcript_payload_to_text", lambda payload: payload["text"])
    processor = ModulateAsyncProcessor(api_key="test-key", session=object())
    processor.push_frame = AsyncMock()
    direction = FrameDirection.DOWNSTREAM
    try:
        for _ in range(4):  # Larger than the limit as raw audio.
            await processor.process_frame(
                InputAudioRawFrame(audio=bytes(320), sample_rate=16000, num_channels=1), direction
            )
        await processor.process_frame(EndFrame(), direction)
        frames = [call.args[0] for call in processor.push_frame.call_args_list]
        assert submit.await_count == int(submitted)
        assert sum(isinstance(frame, ErrorFrame) for frame in frames) == int(not submitted)
    finally:
        processor._buffer.close()


@pytest.mark.asyncio
async def test_invalid_provider_payload_never_triggers_a_second_submission(monkeypatch):
    submit = AsyncMock(return_value=None)
    monkeypatch.setattr("src.cloud_async_stt.transcribe_with_deepgram_pre_recorded", submit)
    processor = DeepgramAsyncProcessor(api_key="test-key", language="de", session=object())
    processor.push_frame = AsyncMock()
    direction = FrameDirection.DOWNSTREAM
    try:
        await processor.process_frame(
            InputAudioRawFrame(audio=bytes(320), sample_rate=16000, num_channels=1), direction
        )
        await processor.process_frame(EndFrame(), direction)
        submit.assert_awaited_once()
        assert any(isinstance(call.args[0], ErrorFrame) for call in processor.push_frame.call_args_list)
    finally:
        processor._buffer.close()


@pytest.mark.asyncio
async def test_shared_cloud_cancel_releases_capture_wav_without_opening_or_uploading():
    processor = SpeechmaticsAsyncProcessor(api_key="test-key", language="de", session=object())
    processor.push_frame = AsyncMock()
    processor._transcribe_wav = AsyncMock(return_value="Canceled transcript.")
    artifact = Mock()
    artifact.open_async = AsyncMock(return_value=Mock(spec=["close"]))
    artifact.release_async = AsyncMock()
    assert processor.adopt_capture_wav_artifact(artifact)
    direction = FrameDirection.DOWNSTREAM
    try:
        await processor.process_frame(
            InputAudioRawFrame(audio=b"\x01\x02" * 160, sample_rate=16000, num_channels=1), direction
        )
        await processor.process_frame(CancelFrame(), direction)
        artifact.open_async.assert_not_awaited()
        artifact.release_async.assert_awaited_once()
        processor._transcribe_wav.assert_not_awaited()
        assert not processor.adopt_capture_wav_artifact(artifact)
    finally:
        processor._buffer.close()
