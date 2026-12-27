"""Use real MPEG packets and the shipped decoder, without a provider request."""

import asyncio
import struct
import threading
from unittest.mock import AsyncMock

import pytest

from src import audio_prepare, openrouter_audio, web_api
from src.core.provider_audio_formats import (
    AZURE_MAI_MAX_AUDIO_BYTES,
    AZURE_MAI_MAX_AUDIO_DURATION_MS,
    OPENROUTER_MAI2_MAX_AUDIO_DURATION_MS,
    OPENROUTER_MAI25_MAX_AUDIO_BYTES,
    AudioInputFormat,
)
from src.file_transcription_parts import transcribe_mp3_parts
from src.runtime.media_tools import find_media_tool
from src.runtime.mp3_frames import scan_mp3_frames


@pytest.fixture(autouse=True)
def media_tools():
    if not find_media_tool("ffmpeg") or not find_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are unavailable")


def ape_tag(value=b"test"):
    title = struct.pack("<II", len(value), 0) + b"Title\x00" + value

    def descriptor(flags):
        return struct.pack("<8sIIII8x", b"APETAGEX", 2000, len(title) + 32, 1, flags)

    return descriptor(0xA0000000) + title + descriptor(0x80000000)


@pytest.mark.parametrize("tag", [b"", ape_tag(), ape_tag()[32:]], ids=["bare", "ape", "missing_header"])
def test_admission_and_meta_use_the_same_complete_mp3_clock(tmp_path, tag):
    source = tmp_path / "short.mp3"
    # 3,536 silent 16 kHz packets of 36 ms. Applying the first 8 kbit/s
    # bitrate to the later 160 kbit/s packets overestimates this as 33 min.
    quiet = b"\xff\xf3\x18\xc4" + bytes(32)
    dense = b"\xff\xf3\xe8\xc4" + bytes(716)
    source.write_bytes(quiet * 836 + dense * 2700 + tag)
    seconds = web_api._probe_media_duration_seconds(source)
    assert seconds == pytest.approx(127.296, abs=0.001)
    web_api._validate_provider_media_duration(
        provider="mistral_async", model="voxtral-small-transcribe-3-0", duration_seconds=seconds, workflow_label="file"
    )
    probe = audio_prepare.probe_audio_input_file(source)
    assert probe.duration_ms == 127_296
    _, selection = audio_prepare.resolve_provider_audio_selection(
        provider="meta_stt_async", model="muse-voice-transcribe-1.0", probe=probe
    )
    assert selection.audio_format == AudioInputFormat.WAV_PCM16


@pytest.mark.asyncio
async def test_large_ape_metadata_is_not_counted_in_every_upload(tmp_path, monkeypatch):
    source = tmp_path / "large-tag.mp3"
    packet = b"\xff\xf3\x84\xc4" + bytes(188)
    source.write_bytes(packet * 1000 + ape_tag(b"x" * 512_000))

    async def cut(_ffmpeg, _source, candidate, _minimum, _maximum):
        return candidate

    monkeypatch.setattr(openrouter_audio, "_silence_cut", cut)
    plan = await openrouter_audio.plan_mp3_audio_parts(source, max_audio_bytes=100_000)
    assert plan.duration_ms == 24_000
    assert len(plan.parts) == 3
    assert plan.overlap_ms >= 2_900


@pytest.mark.parametrize("index", [8, 23, -9])
def test_inconsistent_ape_headers_require_a_decoder_check(tmp_path, index):
    source = tmp_path / "tag.mp3"
    tag = bytearray(ape_tag())
    tag[index] ^= 0x40
    source.write_bytes((b"\xff\xf3\x84\xc4" + bytes(188)) * 100 + tag)
    assert scan_mp3_frames(source) is None


def test_admission_rejects_an_underestimated_ape_file_above_the_soniox_limit(tmp_path):
    source = tmp_path / "long.mp3"
    # Reversing the rates fools the bitrate estimate in the other direction.
    dense = b"\xff\xf3\xe8\xc4" + bytes(716)
    quiet = b"\xff\xf3\x18\xc4" + bytes(32)
    source.write_bytes(dense * 836 + quiet * 500_831 + ape_tag())
    seconds = web_api._probe_media_duration_seconds(source)
    assert seconds > 18_000
    assert seconds == pytest.approx(18_060.012)
    with pytest.raises(ValueError, match="300 minutes"):
        web_api._validate_provider_media_duration(
            provider="soniox_async", model="stt-async-v3", duration_seconds=seconds, workflow_label="file"
        )
    with pytest.raises(audio_prepare.ProviderAudioPreparationError, match="10 minutes"):
        audio_prepare.resolve_provider_audio_selection(
            provider="meta_stt_async",
            model="muse-voice-transcribe-1.0",
            probe=audio_prepare.probe_audio_input_file(source),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "byte_limit,duration_limit",
    [
        (OPENROUTER_MAI25_MAX_AUDIO_BYTES, OPENROUTER_MAI2_MAX_AUDIO_DURATION_MS),
        (AZURE_MAI_MAX_AUDIO_BYTES, AZURE_MAI_MAX_AUDIO_DURATION_MS),
    ],
    ids=["openrouter", "azure"],
)
async def test_rate_change_at_two_hours_cannot_hide_a_duration_overrun(tmp_path, byte_limit, duration_limit):
    # FFprobe's final PTS plus duration is 7,199,976 ms. Decoding the file
    # yields 7,200,058 ms. A pass-through would break both providers' caps.
    source = tmp_path / "mixed.mp3"
    first = b"\xff\xfb\x94\xc4" + bytes(380)  # 48 kHz at 128 kbit/s
    second = b"\xff\xe3\x18\xc4" + bytes(68)  # 8 kHz at 8 kbit/s
    source.write_bytes(first * 626 + second * 99_793)
    limits = {"max_audio_bytes": byte_limit, "max_duration_ms": duration_limit}
    plan = await openrouter_audio.plan_mp3_audio_parts(source, **limits)
    assert plan.duration_ms > limits["max_duration_ms"]
    assert not plan.passthrough and len(plan.parts) == 2
    async with openrouter_audio.mp3_audio_parts(source, manifest=plan, **limits) as parts:
        async for part in parts:
            probe = await asyncio.to_thread(audio_prepare.probe_audio_input_file, part.path)
            assert 0 < probe.duration_ms <= limits["max_duration_ms"]
            assert part.path.stat().st_size <= limits["max_audio_bytes"]


@pytest.mark.asyncio
async def test_matching_mpeg_headers_with_no_decodable_samples_never_reach_a_request(tmp_path):
    source = tmp_path / "corrupt.mp3"
    source.write_bytes((b"\xff\xf3\x84\xc4" + b"\xff" * 188) * 2)
    upload = AsyncMock(return_value={"text": ""})
    with pytest.raises((audio_prepare.AudioFormatProbeError, audio_prepare.ProviderAudioPreparationError)):
        await transcribe_mp3_parts(
            source=source,
            provider="openrouter_stt",
            max_audio_bytes=18_746_928,
            max_duration_ms=7_200_000,
            request_shape={},
            transcribe=upload,
        )
    upload.assert_not_awaited()
    with pytest.raises(audio_prepare.AudioFormatProbeError):
        await asyncio.to_thread(audio_prepare.probe_audio_input_file, source)


def test_decoder_warning_with_recoverable_packets_is_not_an_empty_recording(tmp_path):
    source = tmp_path / "recoverable.mp3"
    bad_packet = b"\xff\xf3\x84\xc4" + b"\xff" * 188
    good_packet = b"\xff\xf3\x84\xc4" + bytes(188)
    source.write_bytes(bad_packet * 2 + good_packet * 100)
    assert audio_prepare.probe_audio_input_file(source).duration_ms == 2_448


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["probe", "plan", "reopen"])
async def test_cancel_during_generated_mp3_check_waits_before_removing_the_file(tmp_path, monkeypatch, stage):
    source = tmp_path / "source.wav"
    source.write_bytes(b"fixture")
    loop = asyncio.get_running_loop()
    checking = asyncio.Event()
    resume = threading.Event()
    generated = []

    async def generate(_command, target):
        target.write_bytes(b"generated")
        generated.append(target)

    def wait_while_open(path):
        with path.open("rb"):
            loop.call_soon_threadsafe(checking.set)
            assert resume.wait(5)

    def probe(path):
        if path == source:
            return audio_prepare.ProbedAudioInput(AudioInputFormat.WAV_PCM16, "wav", "pcm_s16le", 16000, 1, 24, 7)
        if stage == "probe":
            wait_while_open(path)
        return audio_prepare.ProbedAudioInput(AudioInputFormat.MP3, "mp3", "mp3", 16000, 1, 24, 9)

    digest = audio_prepare._mp3_digest

    def check_bytes(path):
        wait_while_open(path)
        return digest(path)

    async def prepare():
        route = {"provider": "azure_mai", "model": "MAI-Transcribe-2"}
        async with audio_prepare.prepare_provider_audio_file(source, **route) as prepared:
            options = {"max_audio_bytes": 100, "prepared_audio": prepared}
            if stage == "plan":
                monkeypatch.setattr(audio_prepare, "_mp3_digest", check_bytes)
            plan = await openrouter_audio.plan_mp3_audio_parts(prepared.path, **options)
            if stage == "reopen":
                monkeypatch.setattr(audio_prepare, "_mp3_digest", check_bytes)
            async with openrouter_audio.mp3_audio_parts(prepared.path, manifest=plan, **options) as parts:
                await anext(parts)
            pytest.fail("A cancelled preparation must not yield an upload")

    monkeypatch.setattr(audio_prepare, "probe_audio_input_file", probe)
    monkeypatch.setattr(audio_prepare, "_run_generated_preparation", generate)
    task = asyncio.create_task(prepare())
    try:
        await asyncio.wait_for(checking.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        waiting = not task.done() and generated[0].is_file()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert waiting
    assert source.read_bytes() == b"fixture"
    assert not generated[0].exists()
