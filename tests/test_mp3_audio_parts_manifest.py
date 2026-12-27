import asyncio
import json
import math
import struct
import subprocess
import threading
import tracemalloc
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from src import openrouter_audio as audio
from src.audio_prepare import ProbedAudioInput, ProviderAudioPreparationError, probe_audio_input_file
from src.core.provider_audio_formats import AudioInputFormat
from src.runtime import mp3_frames as frame_scanner
from src.runtime.ffmpeg_commands import mp3_transcode_args, pcm_pipe_decode_args
from src.runtime.media_tools import find_media_tool
from src.runtime.subprocess_utils import hidden_subprocess_kwargs


@pytest.fixture(scope="module")
def ffmpeg_tools():
    ffmpeg = find_media_tool("ffmpeg")
    if not ffmpeg or not find_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are unavailable")
    return ffmpeg


@pytest.fixture(scope="module")
def encoded_recording(tmp_path_factory, ffmpeg_tools):
    directory = tmp_path_factory.mktemp("recording")
    source = directory / "source.wav"
    # A short repeating tone and a genuine quiet interval exercise the shipped
    # PCM codec path without depending on full-build lavfi/silencedetect.
    second = struct.pack("<16000h", *(int(2000 * math.sin(i * math.tau * 440 / 16000)) for i in range(16000)))
    with wave.open(str(source), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        for index in range(65):
            output.writeframes(b"\0" * 32_000 if 25 <= index <= 27 else second)
    target = directory / "source.mp3"
    subprocess.run(
        mp3_transcode_args(ffmpeg_tools, source, target),
        check=True,
        capture_output=True,
        timeout=30,
        **hidden_subprocess_kwargs(),
    )
    return target.read_bytes()


@pytest.fixture
def recording(tmp_path, encoded_recording):
    target = tmp_path / "source.mp3"
    target.write_bytes(encoded_recording)
    return target


@pytest.fixture(scope="module")
def mp3_frames(tmp_path_factory, ffmpeg_tools):
    """Encode bare frames, as in an MP3 recorded without a seekable output."""
    directory = tmp_path_factory.mktemp("vbr")
    source = directory / "source.wav"
    target = directory / "source.mp3"

    def frames(bitrate, pcm, sample_rate=16_000, *, write_xing=False):
        with wave.open(str(source), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(sample_rate)
            output.writeframes(pcm)
        command = mp3_transcode_args(ffmpeg_tools, source, target, bitrate=bitrate, sample_rate=sample_rate)
        command[-1:-1] = ["-write_xing", str(int(write_xing)), "-id3v2_version", "0"]
        subprocess.run(command, check=True, capture_output=True, timeout=30, **hidden_subprocess_kwargs())
        return target.read_bytes()

    return frames


@pytest.fixture(scope="module")
def variable_bitrate_frames(mp3_frames):
    """Two bitrates. The only sound is in the last second."""
    tone = struct.pack("<16000h", *(int(8000 * math.sin(i * math.tau * 440 / 16000)) for i in range(16000)))
    return mp3_frames("160k", bytes(6 * 32_000)), mp3_frames("32k", bytes(33 * 32_000) + tone)


@pytest.mark.asyncio
@pytest.mark.parametrize("size_limit", [125_000, 500_000])
async def test_vbr_without_xing_keeps_the_last_second_and_respects_the_duration_limit(
    tmp_path, variable_bitrate_frames, size_limit
):
    source = tmp_path / "variable.mp3"
    source.write_bytes(b"".join(variable_bitrate_frames))
    # The first six seconds suggest ~13 s for a 40 s recording. A byte
    # limit can truncate its tail, or a duration limit can be missed entirely.
    limits = {"max_audio_bytes": size_limit, "max_duration_ms": 30_000}
    manifest = await audio.plan_mp3_audio_parts(source, **limits)
    restored = audio.AudioPartsManifest.from_dict(manifest.to_dict())
    assert 40_000 <= restored.duration_ms < 40_250
    assert not restored.passthrough
    async with audio.mp3_audio_parts(source, **limits, manifest=restored) as parts:
        async for part in parts:
            assert part.path.stat().st_size <= size_limit
            assert probe_audio_input_file(part.path).duration_ms <= 30_000
            if part.index == part.count:
                pcm = await asyncio.to_thread(
                    subprocess.run,
                    pcm_pipe_decode_args(find_media_tool("ffmpeg"), part.path, sample_rate=16_000),
                    check=True,
                    capture_output=True,
                    timeout=30,
                    **hidden_subprocess_kwargs(),
                )
                onset = next(
                    i for i, (sample,) in enumerate(struct.iter_unpack("<h", pcm.stdout)) if abs(sample) > 1000
                )
                assert abs(part.start_ms + onset / 16 - 39_000) <= part.timestamp_tolerance_ms


@pytest.mark.asyncio
async def test_overestimated_vbr_duration_does_not_force_an_unnecessary_split(tmp_path, variable_bitrate_frames):
    source = tmp_path / "variable.mp3"
    source.write_bytes(b"".join(reversed(variable_bitrate_frames)))
    limits = {"max_audio_bytes": source.stat().st_size, "max_duration_ms": 45_000}
    manifest = await audio.plan_mp3_audio_parts(source, **limits)
    assert manifest.passthrough
    assert 40_000 <= manifest.duration_ms < 40_250
    async with audio.mp3_audio_parts(source, **limits, manifest=manifest) as parts:
        assert [part.path async for part in parts] == [source]


@pytest.mark.asyncio
async def test_indexed_vbr_uses_local_frame_sizes_before_making_trial_copies(
    tmp_path, variable_bitrate_frames, monkeypatch
):
    source = tmp_path / "variable.mp3"
    source.write_bytes(b"".join(variable_bitrate_frames))

    async def unexpected_copy(_command, _target):
        pytest.fail("The frame table already identifies a safe byte boundary")

    monkeypatch.setattr(audio, "_run_part_command", unexpected_copy)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=125_000)
    assert manifest.parts[-1].core_end_ms == manifest.duration_ms
    assert all(left.end_ms < right.end_ms for left, right in zip(manifest.parts, manifest.parts[1:], strict=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("spare_bytes", [10_000, 1_000])
async def test_large_id3_tag_does_not_force_extra_requests_after_packet_copy(
    tmp_path, variable_bitrate_frames, spare_bytes
):
    source = tmp_path / "tagged.mp3"
    # 512 KiB of ID3v2 padding. The packet copy drops it, so the complete
    # audio fits a single request even though the original does not.
    frames = variable_bitrate_frames[1]
    original = b"ID3\x04\x00\x00\x00\x20\x00\x00" + bytes(512 * 1024) + frames
    source.write_bytes(original)
    limits = {"max_audio_bytes": len(frames) + spare_bytes}
    manifest = await audio.plan_mp3_audio_parts(source, **limits)
    assert not manifest.passthrough and len(manifest.parts) == 1
    async with audio.mp3_audio_parts(source, **limits, manifest=manifest) as parts:
        part = await anext(parts)
        assert part.path.stat().st_size <= limits["max_audio_bytes"]
        assert part.path.read_bytes().endswith(frames)
    assert source.read_bytes() == original


@pytest.mark.asyncio
async def test_complete_packet_copy_preserves_leading_sound_and_gapless_padding_at_eight_khz(tmp_path, mp3_frames):
    source = tmp_path / "intro.mp3"
    pulse = struct.pack("<2400h", *(int(8000 * math.sin(i * math.tau * 440 / 8000)) for i in range(2400)))
    frames = await asyncio.to_thread(mp3_frames, "32k", pulse + bytes(5700 * 16), 8000, write_xing=True)
    source.write_bytes(b"ID3\x04\x00\x00\x00\x00\x40\x00" + bytes(8192) + frames)
    async with audio.mp3_audio_parts(source, max_audio_bytes=30_000) as parts:
        part = await anext(parts)
        assert part.count == 1 and part.path != source
        decoded = await asyncio.to_thread(
            subprocess.run,
            pcm_pipe_decode_args(find_media_tool("ffmpeg"), part.path, sample_rate=8000),
            capture_output=True,
            check=True,
            timeout=30,
            **hidden_subprocess_kwargs(),
        )
        assert len(decoded.stdout) == 6 * 8000 * 2
        assert max(abs(value) for (value,) in struct.iter_unpack("<h", decoded.stdout[:4800])) > 1000


@pytest.mark.asyncio
@pytest.mark.usefixtures("ffmpeg_tools")
async def test_stale_xing_frame_count_cannot_shorten_the_recording(tmp_path):
    source = tmp_path / "stale.mp3"
    frame = b"\xff\xf3\x84\xc4" + bytes(188)  # MPEG-2 Layer III, 24 ms
    # A Xing header after the mono side information declares just 100 frames.
    xing = frame[:13] + b"Xing" + struct.pack(">II", 1, 100) + frame[25:]
    source.write_bytes(xing + frame * 1_000)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=500_000)
    assert manifest.duration_ms == 24_000


@pytest.mark.asyncio
@pytest.mark.usefixtures("ffmpeg_tools")
async def test_last_upload_owns_the_tail_already_covered_by_its_overlap(tmp_path, monkeypatch):
    # 24 s at 64 kbit/s. A nominal 11.4 s core plus 1.9 s of trailing
    # context reaches EOF in the second part.
    source = tmp_path / "tail.mp3"
    source.write_bytes((b"\xff\xf3\x84\xc4" + bytes(188)) * 1_000)

    async def cut(_ffmpeg, _source, candidate, _minimum, _maximum):
        return candidate

    monkeypatch.setattr(audio, "require_media_tool", lambda _tool: "ffmpeg")
    monkeypatch.setattr(audio, "_silence_cut", cut)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=500_000, max_duration_ms=15_300)
    assert len(manifest.parts) == 2
    assert manifest.parts[-1].core_end_ms == manifest.parts[-1].end_ms == 24_000


@pytest.mark.asyncio
@pytest.mark.parametrize("trailing", [b"", b"JUNK"])
async def test_complete_last_frame_fits_a_hard_limit_just_above_the_soft_target(
    tmp_path, mp3_frames, monkeypatch, trailing
):
    source = tmp_path / "rounded.mp3"
    # 1,030 frames of 24 ms. A nominal end at 24,700 ms is already inside
    # the last packet. The 15,300 ms hard limit admits all remaining frames.
    frames = await asyncio.to_thread(mp3_frames, "64k", bytes(25 * 48_000), 24_000)
    source.write_bytes(frames[: 1030 * 192] + trailing)

    async def cut(_ffmpeg, _source, candidate, _minimum, _maximum):
        return candidate

    monkeypatch.setattr(audio, "_silence_cut", cut)
    limits = {"max_audio_bytes": 500_000, "max_duration_ms": 15_300}
    manifest = await audio.plan_mp3_audio_parts(source, **limits)
    assert len(manifest.parts) == 2
    assert manifest.parts[-1].core_end_ms == manifest.duration_ms == 24_720
    async with audio.mp3_audio_parts(source, **limits, manifest=manifest) as parts:
        async for part in parts:
            assert audio._scan_mp3_frames(part.path).duration_ms <= limits["max_duration_ms"]


@pytest.mark.asyncio
async def test_copied_parts_check_decodability_without_a_second_process(recording, monkeypatch):
    probes = []
    probe = audio.probe_audio_input_file

    def tracked(path):
        probes.append(path)
        return probe(path)

    monkeypatch.setattr(audio, "probe_audio_input_file", tracked)
    async with audio.mp3_audio_parts(recording, max_audio_bytes=recording.stat().st_size // 3) as parts:
        assert len([part async for part in parts]) >= 3
    assert probes == [recording, recording]


@pytest.mark.asyncio
async def test_packet_copy_requires_a_decoded_sample_before_upload(recording, monkeypatch):
    run = audio._run_ffmpeg

    async def no_samples(command, **kwargs):
        status, stdout, stderr = await run(command, **kwargs)
        if "copy" in command:
            return 0, b"", b""
        return status, stdout, stderr

    monkeypatch.setattr(audio, "_run_ffmpeg", no_samples)
    with pytest.raises(ProviderAudioPreparationError):
        async with audio.mp3_audio_parts(recording, max_audio_bytes=recording.stat().st_size // 3) as parts:
            await anext(parts)


def test_file_duration_matches_vbr_packet_clock(tmp_path, variable_bitrate_frames):
    from src import web_api

    source = tmp_path / "variable.mp3"
    source.write_bytes(b"".join(variable_bitrate_frames))
    assert 40 <= web_api._probe_media_duration_seconds(source) < 40.25


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["trailing_bytes", "unavailable_mapping"])
async def test_nonindexable_mp3_counts_samples_even_when_metadata_underestimates_duration(
    tmp_path, variable_bitrate_frames, reason, monkeypatch
):
    source = tmp_path / "variable.mp3"
    source.write_bytes(b"".join(variable_bitrate_frames) + (b"JUNK" if reason == "trailing_bytes" else b""))
    if reason == "unavailable_mapping":

        def cannot_map(*_args, **_kwargs):
            raise OSError("File mapping unavailable")

        monkeypatch.setattr(frame_scanner.mmap, "mmap", cannot_map)
    assert audio._scan_mp3_frames(source) is None
    limits = {"max_audio_bytes": source.stat().st_size, "max_duration_ms": 45_000}
    manifest = await audio.plan_mp3_audio_parts(source, **limits)
    assert manifest.passthrough
    assert 40_000 <= manifest.duration_ms < 40_250
    async with audio.mp3_audio_parts(source, **limits, manifest=manifest) as parts:
        assert [part.path async for part in parts] == [source]


@pytest.mark.asyncio
async def test_recovered_mapping_cannot_mix_gapless_sample_time_with_packet_time(recording, monkeypatch):
    from src.audio_prepare import prepare_provider_audio_file

    # A temporary mapping failure makes preparation use the decoded sample
    # count. A subsequent index sees the encoder delay and padding as well.
    monkeypatch.setattr(frame_scanner, "scan_mp3_frames", lambda _path: None)
    route = {"provider": "openrouter_stt", "model": "microsoft/mai-transcribe-2.5"}
    async with prepare_provider_audio_file(recording, **route) as prepared:
        index = audio._scan_mp3_frames(recording)
        assert index is not None and index.duration_ms > prepared.duration_ms
        plan_windows = audio._plan_windows

        async def verify_clock(source, **options):
            assert options["duration_ms"] == prepared.duration_ms
            assert options["frame_index"] is None
            return await plan_windows(source, **options)

        monkeypatch.setattr(audio, "_plan_windows", verify_clock)
        plan = await audio.plan_mp3_audio_parts(recording, max_audio_bytes=350_000, prepared_audio=prepared)
        assert len(plan.parts) == 2 and plan.parts[-1].core_end_ms == prepared.duration_ms


@pytest.mark.asyncio
async def test_mixed_sample_rate_clock_does_not_multiply_every_packet_by_the_final_frame_duration(tmp_path, mp3_frames):
    source = tmp_path / "mixed.mp3"
    first = await asyncio.to_thread(mp3_frames, "128k", bytes(6 * 96_000), 48_000)
    second = await asyncio.to_thread(mp3_frames, "64k", bytes(12 * 16_000), 8_000)
    source.write_bytes(first + second)
    assert audio._scan_mp3_frames(source) is None
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=500_000, max_duration_ms=19_000)
    assert manifest.passthrough
    assert abs(manifest.duration_ms - 18_000) < 250


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,progress",
    [
        (0, b""),
        (0, b"out_time_us=4200000\nprogress=end"),
        (0, b"total_size=N/A\nprogress=end"),
        (0, b"total_size=0\nprogress=end"),
        (0, b"total_size=-16\nprogress=end"),
        (0, b"total_size=177\nprogress=end"),
        (0, b"total_size=1_600\nprogress=end"),
        (0, b"total_size=16000\nprogress=continue\nprogress=end"),
        (0, b"total_size=16000\nprogress=end\ntruncated"),
        (0, b"total_size=16000\nprogress=continue"),
        (1, b"total_size=16000\nprogress=end"),
    ],
)
async def test_decode_clock_rejects_incomplete_or_invalid_sample_counts(tmp_path, monkeypatch, code, progress):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    estimate = replace(audio.probe_audio_input_file(source), duration_is_estimate=True)
    monkeypatch.setattr(audio, "probe_audio_input_file", lambda _path: estimate)

    async def probe(_command, **kwargs):
        assert kwargs["max_stdout_bytes"] <= 4096
        return code, progress, b""

    monkeypatch.setattr(audio, "require_media_tool", lambda _tool: "ffmpeg")
    monkeypatch.setattr(audio, "_run_ffmpeg", probe)
    with pytest.raises(ProviderAudioPreparationError, match="sample count"):
        await audio.plan_mp3_audio_parts(source, max_audio_bytes=1_000_000)


@pytest.mark.asyncio
async def test_saved_truncated_vbr_manifest_is_rejected_before_yield(tmp_path, variable_bitrate_frames):
    source = tmp_path / "variable.mp3"
    source.write_bytes(b"".join(variable_bitrate_frames))
    legacy = audio.AudioPartsManifest(
        12_902,
        source.stat().st_size,
        125_000,
        None,
        (
            audio.AudioPartWindow(1, 3, 0, 5_250, 0, 4_500),
            audio.AudioPartWindow(2, 3, 3_750, 9_750, 4_500, 9_000),
            audio.AudioPartWindow(3, 3, 8_250, 12_902, 9_000, 12_902),
        ),
        overlap_ms=1_500,
    )
    with pytest.raises(ProviderAudioPreparationError, match="no longer matches"):
        async with audio.mp3_audio_parts(source, max_audio_bytes=125_000, manifest=legacy) as parts:
            await anext(parts)


@pytest.mark.asyncio
async def test_single_unconfirmed_frame_still_requires_a_format_probe(tmp_path, monkeypatch):
    source = tmp_path / "short.mp3"
    source.write_bytes(b"\xff\xf3\x84\xc4" + bytes(188))

    def reject(_path):
        raise ProviderAudioPreparationError("No second header")

    monkeypatch.setattr(audio, "probe_audio_input_file", reject)
    with pytest.raises(ProviderAudioPreparationError, match="second header"):
        await audio.plan_mp3_audio_parts(source, max_audio_bytes=1_000)


@pytest.mark.asyncio
async def test_real_mp3_manifest_is_fixed_complete_and_one_derivative(recording):
    maximum = 300_000
    manifest = await audio.plan_mp3_audio_parts(recording, max_audio_bytes=maximum)
    restored = audio.AudioPartsManifest.from_dict(json.loads(json.dumps(manifest.to_dict())))
    assert restored == manifest
    assert len(manifest.parts) >= 2
    assert manifest.overlap_ms == 8_000
    assert manifest.timestamp_tolerance_ms == 250
    assert manifest.parts[0].core_start_ms == 0
    assert manifest.parts[-1].core_end_ms == probe_audio_input_file(recording).duration_ms
    for left, right in zip(manifest.parts, manifest.parts[1:], strict=False):
        assert left.core_end_ms == right.core_start_ms
        assert left.end_ms - right.start_ms == 8_000
    paths = []
    async with audio.mp3_audio_parts(recording, max_audio_bytes=maximum, manifest=restored) as iterator:
        async for part in iterator:
            assert part.count == len(manifest.parts)
            assert 0 < part.path.stat().st_size <= maximum
            assert probe_audio_input_file(part.path).audio_format == AudioInputFormat.MP3
            assert list(part.path.parent.iterdir()) == [part.path]
            assert part.start_ms == manifest.parts[part.index - 1].start_ms
            assert part.timestamp_tolerance_ms == 250
            paths.append(part.path)
    assert all(not path.exists() for path in paths)
    assert recording.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_delta", [0, 1])
async def test_original_fits_true_limits_above_target_and_is_unchanged(recording, limit_delta):
    original = recording.read_bytes()
    duration = probe_audio_input_file(recording).duration_ms
    maximum = len(original) + limit_delta
    manifest = await audio.plan_mp3_audio_parts(
        recording, max_audio_bytes=maximum, max_duration_ms=duration, target_audio_bytes=1
    )
    assert manifest.passthrough
    assert manifest.timestamp_tolerance_ms == 0
    async with audio.mp3_audio_parts(
        recording, max_audio_bytes=maximum, max_duration_ms=duration, manifest=manifest
    ) as iterator:
        parts = [part async for part in iterator]
        assert len(parts) == 1
        assert parts[0].path == recording
        assert parts[0].timestamp_tolerance_ms == 0
        assert parts[0].path.read_bytes() == original
    assert recording.read_bytes() == original


@pytest.mark.asyncio
async def test_duration_alone_splits_and_verifies_actual_frame_duration(recording):
    maximum = recording.stat().st_size * 2
    duration_limit = 30_000
    manifest = await audio.plan_mp3_audio_parts(recording, max_audio_bytes=maximum, max_duration_ms=duration_limit)
    assert len(manifest.parts) > 1
    async with audio.mp3_audio_parts(
        recording, max_audio_bytes=maximum, max_duration_ms=duration_limit, manifest=manifest
    ) as iterator:
        async for part in iterator:
            assert probe_audio_input_file(part.path).duration_ms <= duration_limit


@pytest.mark.asyncio
async def test_real_bounded_silence_scan_selects_local_pause(recording):
    cut = await audio._silence_cut(find_media_tool("ffmpeg"), recording, 24_500, 20_500, 28_500)
    assert 25_000 <= cut <= 28_000


@pytest.mark.asyncio
@pytest.mark.usefixtures("ffmpeg_tools")
async def test_source_scan_and_pause_selection_stay_off_the_event_loop(monkeypatch, tmp_path):
    source = tmp_path / "source.mp3"
    source.write_bytes((b"\xff\xf3\x84\xc4" + bytes(188)) * 1_000)
    thread = threading.get_ident()
    scan, silence = audio._scan_mp3_frames, audio._nearest_silence
    calls = []

    def checked(function):
        def run(*args):
            assert threading.get_ident() != thread
            calls.append(function)
            return function(*args)

        return run

    async def decode(_command, **_kwargs):
        return 0, bytes(32_000), b""

    monkeypatch.setattr(audio, "_scan_mp3_frames", checked(scan))
    monkeypatch.setattr(audio, "_nearest_silence", checked(silence))
    monkeypatch.setattr(audio, "_run_ffmpeg", decode)
    await audio.plan_mp3_audio_parts(source, max_audio_bytes=500_000)
    await audio._silence_cut("ffmpeg", source, 1_000, 0, 2_000)
    assert calls == [scan, silence]


@pytest.mark.asyncio
async def test_silence_scan_has_bounded_pcm_and_falls_back_on_decode_failure(monkeypatch, tmp_path):
    commands = []

    async def failed(command, **kwargs):
        commands.append((command, kwargs))
        return 1, b"", b"codec unavailable"

    monkeypatch.setattr(audio, "_run_ffmpeg", failed)
    assert await audio._silence_cut("ffmpeg", tmp_path / "audio.mp3", 100_000, 0, 200_000) == 100_000
    command, options = commands[0]
    assert float(command[command.index("-t") + 1]) == 8
    assert options["max_stdout_bytes"] == 128_000
    assert "silencedetect" not in " ".join(command)


def fake_vbr(monkeypatch, tmp_path):
    source = tmp_path / "vbr.mp3"
    source.write_bytes(b"x" * 500_000)
    probes = {}
    writes = []

    def probe(path):
        path = Path(path)
        duration = 60_000 if path == source else probes[path]
        return ProbedAudioInput(AudioInputFormat.MP3, "mp3", "mp3", 16_000, 1, duration, path.stat().st_size)

    async def copy(command, target):
        start = round(float(command[command.index("-ss") + 1]) * 1000) if "-ss" in command else 0
        duration = round(float(command[command.index("-t") + 1]) * 1000)
        end = start + duration
        dense_ms = max(0, min(30_000, end) - min(30_000, start))
        size = 256 + dense_ms * 15 + (duration - dense_ms) * 5 // 3
        assert not list(target.parent.iterdir())
        target.write_bytes(b"x" * size)
        probes[target] = duration
        writes.append((start, end, size))

    async def cut(_ffmpeg, _source, candidate, _minimum, _maximum):
        return candidate

    monkeypatch.setattr(audio, "probe_audio_input_file", probe)
    monkeypatch.setattr(audio, "_run_part_command", copy)
    monkeypatch.setattr(audio, "_silence_cut", cut)
    monkeypatch.setattr(audio, "require_media_tool", lambda _tool: "ffmpeg")
    return source, writes


@pytest.mark.asyncio
async def test_vbr_refinement_finishes_before_manifest_and_never_changes_count(monkeypatch, tmp_path):
    source, writes = fake_vbr(monkeypatch, tmp_path)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000)
    assert any(size > 250_000 for _, _, size in writes)
    assert len(writes) > len(manifest.parts)
    count = len(manifest.parts)
    planned_writes = len(writes)
    async with audio.mp3_audio_parts(source, max_audio_bytes=250_000, manifest=manifest) as iterator:
        parts = []
        async for part in iterator:
            assert part.count == count
            assert part.path.stat().st_size <= 250_000
            parts.append(part)
    assert len(parts) == count
    assert len(writes) == planned_writes + count
    assert manifest.parts[-1].core_end_ms == 60_000
    assert await audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000) == manifest


@pytest.mark.asyncio
async def test_saved_manifest_rejects_recreated_part_overflow_before_yield(monkeypatch, tmp_path):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000)
    original_copy = audio._run_part_command
    derivatives = []

    async def larger(command, target):
        await original_copy(command, target)
        target.write_bytes(b"x" * 250_001)
        derivatives.append(target)

    monkeypatch.setattr(audio, "_run_part_command", larger)
    with pytest.raises(ProviderAudioPreparationError, match="saved size/duration"):
        async with audio.mp3_audio_parts(source, max_audio_bytes=250_000, manifest=manifest) as iterator:
            await anext(iterator)
    assert derivatives and all(not path.exists() for path in derivatives)


@pytest.mark.asyncio
async def test_saved_manifest_rejects_short_copy_before_yield(monkeypatch, tmp_path):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000)
    original_copy = audio._run_part_command

    async def shorter(command, target):
        command[command.index("-t") + 1] = "1.000"
        await original_copy(command, target)

    monkeypatch.setattr(audio, "_run_part_command", shorter)
    with pytest.raises(ProviderAudioPreparationError, match="duration"):
        async with audio.mp3_audio_parts(source, max_audio_bytes=250_000, manifest=manifest) as iterator:
            await anext(iterator)


@pytest.mark.asyncio
async def test_changed_source_or_provider_limits_reject_saved_manifest(monkeypatch, tmp_path):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000)
    with pytest.raises(ProviderAudioPreparationError, match="different provider"):
        async with audio.mp3_audio_parts(source, max_audio_bytes=250_001, manifest=manifest):
            pytest.fail("must reject changed limits before iteration")
    source.write_bytes(b"changed")
    with pytest.raises(ProviderAudioPreparationError, match="no longer matches"):
        async with audio.mp3_audio_parts(source, max_audio_bytes=250_000, manifest=manifest) as iterator:
            await anext(iterator)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(version=999),
        lambda value: value.pop("version"),
        lambda value: value.update(max_audio_bytes=True),
        lambda value: value.update(source_byte_length=0),
        lambda value: value.update(overlap_ms=8001),
        lambda value: value["parts"][0].update(index=2),
        lambda value: value["parts"][0].update(count=2),
        lambda value: value["parts"][0].update(core_start_ms=1),
        lambda value: value["parts"][0].update(end_ms=1001),
        lambda value: value["parts"][0].update(core_end_ms=999),
    ],
)
def test_saved_manifest_strictly_rejects_invalid_bounds_and_types(mutate):
    manifest = audio.AudioPartsManifest(
        1000, 100, 200, None, (audio.AudioPartWindow(1, 1, 0, 1000, 0, 1000),), True, 0, timestamp_tolerance_ms=0
    )
    payload = manifest.to_dict()
    mutate(payload)
    with pytest.raises(ProviderAudioPreparationError):
        audio.AudioPartsManifest.from_dict(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["break", "failure", "cancel"])
async def test_consumer_exit_cleans_only_derivative(monkeypatch, tmp_path, outcome):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    manifest = await audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000)
    paths = []

    async def consume():
        async with audio.mp3_audio_parts(source, max_audio_bytes=250_000, manifest=manifest) as iterator:
            async for part in iterator:
                paths.append(part.path)
                if outcome == "failure":
                    raise RuntimeError("consumer")
                if outcome == "cancel":
                    raise asyncio.CancelledError
                break

    if outcome == "break":
        await consume()
    else:
        with pytest.raises(RuntimeError if outcome == "failure" else asyncio.CancelledError):
            await consume()
    assert len(paths) == 1
    assert not paths[0].exists()
    assert not paths[0].parent.exists()
    assert source.exists()


@pytest.mark.asyncio
async def test_cancelled_planning_cleans_partial_derivative(monkeypatch, tmp_path):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    started = asyncio.Event()
    paths = []

    async def copy(_command, target):
        target.write_bytes(b"partial")
        paths.append(target)
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(audio, "_run_part_command", copy)
    task = asyncio.create_task(audio.plan_mp3_audio_parts(source, max_audio_bytes=250_000))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(paths) == 1
    assert not paths[0].parent.exists()
    assert source.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("measuring_mp3", [False, True])
async def test_repeated_cancel_reaps_child_before_return(monkeypatch, tmp_path, measuring_mp3):
    started = asyncio.Event()
    killed = asyncio.Event()
    reaped = asyncio.Event()

    class Process:
        returncode = None

        def kill(self):
            killed.set()

    process = Process()

    async def spawn(*_args, **_kwargs):
        return process

    async def communicate(_process, **_kwargs):
        started.set()
        await reaped.wait()
        process.returncode = -9
        return b"", b""

    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(audio, "communicate_or_kill_on_cancel", communicate)
    monkeypatch.setattr(audio, "require_media_tool", lambda _tool: "ffmpeg")
    task = asyncio.create_task(
        audio._decoded_mp3_duration_ms(tmp_path / "input.mp3") if measuring_mp3 else audio._run_ffmpeg(["ffmpeg"])
    )
    await started.wait()
    task.cancel()
    await killed.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    reaped.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.returncode == -9


@pytest.mark.asyncio
async def test_cancellation_during_spawn_keeps_and_reaps_child_ownership(monkeypatch):
    spawning = asyncio.Event()
    finish_spawn = asyncio.Event()
    killed = asyncio.Event()

    class Process:
        returncode = None

        def kill(self):
            killed.set()

    process = Process()

    async def spawn(*_args, **_kwargs):
        spawning.set()
        await finish_spawn.wait()
        return process

    async def communicate(_process, **_kwargs):
        await killed.wait()
        process.returncode = -9
        return b"", b""

    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(audio, "communicate_or_kill_on_cancel", communicate)
    task = asyncio.create_task(audio._run_ffmpeg(["ffmpeg"]))
    await spawning.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish_spawn.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed.is_set()
    assert process.returncode == -9


@pytest.mark.asyncio
async def test_impossibly_small_limit_fails_before_upload(monkeypatch, tmp_path):
    source, writes = fake_vbr(monkeypatch, tmp_path)
    with pytest.raises(ProviderAudioPreparationError, match="fit an MP3 part"):
        await audio.plan_mp3_audio_parts(source, max_audio_bytes=1)
    assert len(writes) == 1
    assert source.exists()


@pytest.mark.asyncio
async def test_duration_limit_requires_known_duration(monkeypatch, tmp_path):
    source, _ = fake_vbr(monkeypatch, tmp_path)
    probe = audio.probe_audio_input_file(source)
    monkeypatch.setattr(audio, "probe_audio_input_file", lambda _path: replace(probe, duration_ms=None))
    with pytest.raises(ProviderAudioPreparationError, match="determine the recording duration"):
        await audio.plan_mp3_audio_parts(source, max_audio_bytes=1_000_000, max_duration_ms=30_000)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sample_rate", "end_ms"),
    [(8_000, 6_192), (8_000, 4_123), (16_000, 4_123), (22_050, 4_123), (44_100, 4_123), (48_000, 4_123)],
)
async def test_packet_copy_source_clock_pulse_offset_within_declared_tolerance(
    tmp_path, sample_rate, end_ms, record_property
):
    ffmpeg = find_media_tool("ffmpeg")
    if not ffmpeg or not find_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are unavailable")
    wav = tmp_path / "pulse.wav"
    source = tmp_path / "pulse.mp3"
    target = tmp_path / "part.mp3"
    pulse = [
        int(10_000 * math.sin(index * math.tau * 400 / sample_rate)) if 3.213 <= index / sample_rate < 3.413 else 0
        for index in range(sample_rate * 6)
    ]
    with wave.open(str(wav), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(struct.pack(f"<{len(pulse)}h", *pulse))
    await asyncio.to_thread(
        subprocess.run,
        mp3_transcode_args(ffmpeg, wav, source, sample_rate=sample_rate),
        check=True,
        capture_output=True,
        timeout=30,
        **hidden_subprocess_kwargs(),
    )
    window = audio.AudioPartWindow(1, 1, 2123, end_ms, 2123, end_ms)
    await audio._run_part_command(audio._copy_command(ffmpeg, source, target, window), target)

    def pulse_onset(path):
        # Full decode here is a six-second test reference, never production.
        pcm = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(path),
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-c:a",
                "pcm_s16le",
                "-f",
                "s16le",
                "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=30,
            **hidden_subprocess_kwargs(),
        ).stdout
        return (
            next(index for index, (sample,) in enumerate(struct.iter_unpack("<h", pcm)) if abs(sample) > 1000)
            * 1000
            / sample_rate
        )

    target_onset = await asyncio.to_thread(pulse_onset, target)
    source_onset = await asyncio.to_thread(pulse_onset, source)
    error_ms = abs(target_onset + window.start_ms - source_onset)
    record_property("packet_copy_source_clock_error_ms", round(error_ms, 4))
    assert error_ms <= audio.AudioPart(target, 1, 1).timestamp_tolerance_ms


@pytest.mark.asyncio
async def test_mp3_frame_index_matches_ffprobe_and_fails_closed_on_corrupt_bytes(monkeypatch, recording, tmp_path):
    ffprobe_result = audio.probe_audio_input_file(recording)
    scanned = audio._scan_mp3_frames(recording)
    assert scanned is not None
    assert ffprobe_result.audio_format == AudioInputFormat.MP3
    assert scanned.duration_ms == ffprobe_result.duration_ms
    assert scanned.sample_rate == ffprobe_result.sample_rate
    assert scanned.channels == ffprobe_result.channels
    assert scanned.byte_length == ffprobe_result.byte_length

    # Unexplained trailing bytes require a decoder check.
    corrupted = tmp_path / "trailing.mp3"
    corrupted.write_bytes(recording.read_bytes() + b"JUNK")
    assert audio._scan_mp3_frames(corrupted) is None

    # The decoder can trim encoder delay and padding. Preserve the same
    # ownership boundaries and cover all 65 seconds in either case.
    maximum = recording.stat().st_size // 3
    fast_manifest = await audio.plan_mp3_audio_parts(recording, max_audio_bytes=maximum)
    monkeypatch.setattr(audio, "_scan_mp3_frames", lambda _path: None)
    fallback_manifest = await audio.plan_mp3_audio_parts(recording, max_audio_bytes=maximum)
    assert fallback_manifest.duration_ms == 65_000
    assert abs(fast_manifest.duration_ms - fallback_manifest.duration_ms) <= fast_manifest.timestamp_tolerance_ms
    for fast, fallback in zip(fast_manifest.parts, fallback_manifest.parts, strict=True):
        assert abs(fast.core_start_ms - fallback.core_start_ms) <= fast_manifest.timestamp_tolerance_ms
        assert abs(fast.core_end_ms - fallback.core_end_ms) <= fast_manifest.timestamp_tolerance_ms
    assert fast_manifest.parts[-1].end_ms >= 65_000
    assert fallback_manifest.parts[-1].end_ms >= 65_000


def test_the_frame_index_of_a_long_recording_stays_small(tmp_path):
    # MPEG-2 Layer III, 64 kbit/s, 24 kHz: 192 bytes for every 24 ms.
    frame = b"\xff\xf3\x84\xc4" + bytes(188)
    long_recording = tmp_path / "long.mp3"
    long_recording.write_bytes(frame * 100_000)
    tracemalloc.start()
    try:
        scanned = audio._scan_mp3_frames(long_recording)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert scanned is not None and scanned.duration_ms == 2_400_000
    assert peak < 2_000_000
    assert scanned.byte_offsets.__sizeof__() < 1024  # Uniform frames need no per-frame array.
    assert scanned.window_estimate(24, 48) == (2 * 192, 48)
    assert scanned.window_estimate(2_399_990, 9_999_999) == (192, 24)
    # The recording can be replaced at once, also on Windows.
    long_recording.unlink()


def test_fixed_size_scan_checks_the_whole_file_and_counts_rate_changes(tmp_path):
    frame = b"\xff\xf3\x84\xc4" + bytes(188)  # 64 kbit/s at 24 kHz
    half = b"\xff\xf3\x44\xc4" + bytes(92)  # 32 kbit/s at the same rate
    source = tmp_path / "rates.mp3"
    # Even though the file size is still an exact multiple of 192 bytes,
    # there is one more frame near the end, beyond the first scan block.
    prefix = frame * 65_538
    source.write_bytes(prefix + half + half + frame)
    scanned = audio._scan_mp3_frames(source)
    assert scanned is not None and scanned.duration_ms == 65_541 * 24
    for offset in range(3):
        broken = bytearray(frame)
        broken[offset] = 0
        source.write_bytes(prefix + broken + frame)
        assert audio._scan_mp3_frames(source) is None
