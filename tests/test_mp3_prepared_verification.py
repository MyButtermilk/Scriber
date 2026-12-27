"""Content verification for the MP3 representation selected for a request."""

import os
import threading
from dataclasses import replace

import pytest

from src import audio_prepare, openrouter_audio
from src.audio_prepare import ProviderAudioPreparationError, prepare_provider_audio_file
from src.runtime.media_tools import find_media_tool

ROUTE = {"provider": "openrouter_stt", "model": "microsoft/mai-transcribe-2.5"}
LIMITS = {"max_audio_bytes": 500_000, "max_duration_ms": 30_000}


@pytest.fixture
def recording(tmp_path):
    if not find_media_tool("ffmpeg") or not find_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are unavailable")
    source = tmp_path / "source.mp3"
    source.write_bytes((b"\xff\xf3\x84\xc4" + bytes(188)) * 1_000)
    return source


def replace_audio_byte(path):
    # Keep every packet header, duration, size and displayed timestamp.
    before = path.stat()
    with path.open("r+b") as output:
        output.seek(-1, os.SEEK_END)
        output.write(b"\x01")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.asyncio
@pytest.mark.parametrize("trailing", [b"", b"JUNK"])
async def test_verified_original_avoids_repeated_processes_for_the_same_bytes(recording, monkeypatch, trailing):
    with recording.open("ab") as output:
        output.write(trailing)
    thread = threading.get_ident()
    reads = []
    digest = audio_prepare._mp3_digest

    def checked(path):
        assert threading.get_ident() != thread
        reads.append(path)
        return digest(path)

    monkeypatch.setattr(audio_prepare, "_mp3_digest", checked)
    async with prepare_provider_audio_file(recording, **ROUTE) as prepared:
        assert not prepared.generated
        assert reads == [recording, recording]
        assert "verified_mp3" not in repr(prepared)
        assert prepared.frozen_request_options() == replace(prepared, verified_mp3=None).frozen_request_options()

        def unexpected(*_args):
            pytest.fail("Preparation already verified this exact MP3 and measured it through EOF")

        monkeypatch.setattr(openrouter_audio, "probe_audio_input_file", unexpected)
        monkeypatch.setattr(openrouter_audio, "_scan_mp3_frames", unexpected)
        plan = await openrouter_audio.plan_mp3_audio_parts(recording, **LIMITS, prepared_audio=prepared)
        assert plan.passthrough and plan.duration_ms == 24_000
        async with openrouter_audio.mp3_audio_parts(
            recording, **LIMITS, manifest=plan, prepared_audio=prepared
        ) as parts:
            assert [part.path async for part in parts] == [recording]
    assert reads == [recording] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "plan", "reopen", "duration"])
async def test_reject_same_metadata_replacement_or_modified_duration_before_upload(recording, monkeypatch, stage):
    probe = audio_prepare.probe_audio_input_file

    def checked(path):
        result = probe(path)
        if stage == "prepare":
            replace_audio_byte(path)
        return result

    monkeypatch.setattr(audio_prepare, "probe_audio_input_file", checked)
    with pytest.raises(ProviderAudioPreparationError):
        async with prepare_provider_audio_file(recording, **ROUTE) as prepared:
            if stage == "plan":
                replace_audio_byte(recording)
            if stage == "duration":
                prepared = replace(prepared, duration_ms=1)
            plan = await openrouter_audio.plan_mp3_audio_parts(recording, **LIMITS, prepared_audio=prepared)
            if stage == "reopen":
                replace_audio_byte(recording)
            async with openrouter_audio.mp3_audio_parts(
                recording, **LIMITS, manifest=plan, prepared_audio=prepared
            ) as parts:
                await anext(parts)


@pytest.mark.asyncio
async def test_prepared_mp3_still_uses_the_packet_index_if_a_split_is_required(recording, monkeypatch):
    half = b"\xff\xf3\x44\xc4" + bytes(92)
    recording.write_bytes(recording.read_bytes()[: 500 * 192] + half * 500)
    async with prepare_provider_audio_file(recording, **ROUTE) as prepared:

        async def unexpected_trial(*_args):
            pytest.fail("Clean indexed packets can be planned without a trial copy")

        with monkeypatch.context() as planning:
            planning.setattr(openrouter_audio, "_run_part_command", unexpected_trial)
            plan = await openrouter_audio.plan_mp3_audio_parts(
                recording, max_audio_bytes=95_000, prepared_audio=prepared
            )
        assert not plan.passthrough
        assert len(plan.parts) == 2 and plan.parts[-1].core_end_ms == 24_000
        emitted = []
        async with openrouter_audio.mp3_audio_parts(
            recording, max_audio_bytes=95_000, manifest=plan, prepared_audio=prepared
        ) as parts:
            async for part in parts:
                assert 0 < part.path.stat().st_size <= 95_000
                assert part.path != recording
                emitted.append((part.core_start_ms, part.core_end_ms))
        assert emitted == [(window.core_start_ms, window.core_end_ms) for window in plan.parts]


@pytest.mark.asyncio
async def test_a_generated_azure_remux_checks_its_own_bytes_and_is_cleaned(recording):
    original = b"ID3\x04\x00\x00\x00\x00\x00\x10" + bytes(16) + recording.read_bytes()
    recording.write_bytes(original)
    async with prepare_provider_audio_file(recording, provider="azure_mai", model="MAI-Transcribe-2") as prepared:
        assert prepared.generated and prepared.path != recording
        plan = await openrouter_audio.plan_mp3_audio_parts(prepared.path, **LIMITS, prepared_audio=prepared)
        assert plan.passthrough
        replace_audio_byte(prepared.path)
        with pytest.raises(ProviderAudioPreparationError, match="contents changed"):
            async with openrouter_audio.mp3_audio_parts(
                prepared.path, **LIMITS, manifest=plan, prepared_audio=prepared
            ) as parts:
                await anext(parts)
    assert recording.read_bytes() == original
    assert not prepared.path.exists()


@pytest.mark.asyncio
async def test_external_metadata_without_a_bound_probe_still_requires_full_verification(recording):
    async with prepare_provider_audio_file(recording, **ROUTE) as prepared:
        external = replace(prepared, duration_ms=1, verified_mp3=None)
        plan = await openrouter_audio.plan_mp3_audio_parts(recording, **LIMITS, prepared_audio=external)
        assert plan.duration_ms == 24_000


@pytest.mark.asyncio
async def test_replacing_the_file_during_the_final_content_check_prevents_upload(recording, monkeypatch):
    async with prepare_provider_audio_file(recording, **ROUTE) as prepared:
        plan = await openrouter_audio.plan_mp3_audio_parts(recording, **LIMITS, prepared_audio=prepared)
        digest = audio_prepare._mp3_digest

        def replace_after_read(path):
            result = digest(path)
            before = path.stat()
            other = path.with_name("replacement.mp3")
            other.write_bytes(path.read_bytes()[:-1] + b"\x01")
            os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
            other.replace(path)
            return result

        monkeypatch.setattr(audio_prepare, "_mp3_digest", replace_after_read)
        with pytest.raises(ProviderAudioPreparationError):
            async with openrouter_audio.mp3_audio_parts(
                recording, **LIMITS, manifest=plan, prepared_audio=prepared
            ) as parts:
                await anext(parts)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["other", "oversize"])
async def test_avoid_extra_content_reads_outside_the_prepared_mp3_path(recording, monkeypatch, route):
    def unexpected(_path):
        pytest.fail("No digest is needed for this route or size")

    monkeypatch.setattr(audio_prepare, "_mp3_digest", unexpected)
    if route == "oversize":
        monkeypatch.setitem(audio_prepare._MP3_PROOF_MAX_BYTES, "openrouter_stt", recording.stat().st_size - 1)
        options = ROUTE
    else:
        options = {"provider": "meta_stt_async", "model": "muse-voice-transcribe-1.0"}
    async with prepare_provider_audio_file(recording, **options) as prepared:
        assert prepared.verified_mp3 is None
