"""Both recorded sources are prepared side by side without leaving an encoder behind."""

from __future__ import annotations

import asyncio
import io
import wave
from array import array
from types import SimpleNamespace

import pytest

from src import meeting_finalizer_audio
from src.meeting_finalizer import MeetingFinalizer, PreparedMeetingTrack


@pytest.fixture
def finalizer(tmp_path, monkeypatch):
    finalizer = MeetingFinalizer(None, tmp_path, lambda **_: None, lambda *_: None, artifact_store=SimpleNamespace())
    sources = {"mic_clean", "system"}
    monkeypatch.setattr(finalizer, "_validated_chunks", lambda _id, source: [{}] if source in sources else [])
    return finalizer


def _track(tmp_path, source: str) -> PreparedMeetingTrack:
    return PreparedMeetingTrack(tmp_path / source, 1_000, 0, 16_000, "a" * 64)


def _free_space(monkeypatch, amount: int) -> None:
    monkeypatch.setattr(meeting_finalizer_audio.shutil, "disk_usage", lambda _path: SimpleNamespace(free=amount))


@pytest.mark.asyncio
async def test_sources_overlap_and_keep_their_order(finalizer, tmp_path, monkeypatch) -> None:
    _free_space(monkeypatch, 1 << 40)
    system_ready = asyncio.Event()

    async def prepare(_meeting_id, source, _chunks):
        # The microphone finishes only once the system source has been prepared.
        if source == "system":
            system_ready.set()
        else:
            await asyncio.wait_for(system_ready.wait(), timeout=10)
        return _track(tmp_path, source)

    monkeypatch.setattr(finalizer, "_prepare_lossless_track", prepare)
    tracks = await finalizer._prepare_captured_tracks("m")
    assert list(tracks) == ["mic_clean", "system"]
    assert tracks["mic_clean"].input_sources == ("mic_clean",)


@pytest.mark.asyncio
async def test_a_full_disk_holds_one_pcm_copy_at_a_time(finalizer, tmp_path, monkeypatch) -> None:
    _free_space(monkeypatch, 1 << 30)
    steps: list[str] = []

    async def prepare(_meeting_id, source, _chunks):
        steps.append(f"{source} start")
        await asyncio.sleep(0)
        steps.append(f"{source} end")
        return _track(tmp_path, source)

    monkeypatch.setattr(finalizer, "_prepare_lossless_track", prepare)
    assert list(await finalizer._prepare_captured_tracks("m")) == ["mic_clean", "system"]
    assert steps == ["mic_clean start", "mic_clean end", "system start", "system end"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_the_other_source_settles_before_the_run_fails(finalizer, tmp_path, monkeypatch, cancelled) -> None:
    _free_space(monkeypatch, 1 << 40)
    system_started, microphone_failed = asyncio.Event(), asyncio.Event()
    settled: list[str] = []

    async def prepare(_meeting_id, source, _chunks):
        if source == "mic_clean" and not cancelled:
            await system_started.wait()
            microphone_failed.set()
            raise RuntimeError("encoder failed")
        try:
            system_started.set()
            await (asyncio.Event() if cancelled else microphone_failed).wait()
            await asyncio.sleep(0)
            return _track(tmp_path, source)
        finally:
            settled.append(source)

    monkeypatch.setattr(finalizer, "_prepare_lossless_track", prepare)
    task = asyncio.create_task(finalizer._prepare_captured_tracks("m"))
    await system_started.wait()
    if cancelled:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await task
    assert "system" in settled


@pytest.mark.asyncio
async def test_speaker_intelligence_decodes_only_its_clips(tmp_path) -> None:
    import hashlib
    import wave

    meeting_id = "voice-clips-parity"
    audio_dir = tmp_path / meeting_id / "audio"
    audio_dir.mkdir(parents=True)
    # 12 seconds of varying PCM16 samples so every offset has distinct bytes.
    frames = 12 * 16_000
    pcm = b"".join(((i * 37) % 30_000 - 15_000).to_bytes(2, "little", signed=True) for i in range(frames))
    chunk_path = audio_dir / "system-000000.wav"
    with wave.open(str(chunk_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(pcm)
    chunks = [
        {
            "id": "c0",
            "relativePath": f"{meeting_id}/audio/{chunk_path.name}",
            "startedAtMs": 0,
            "endedAtMs": 12_000,
            "sha256": hashlib.sha256(chunk_path.read_bytes()).hexdigest(),
            "frameCount": frames,
        }
    ]
    finalizer = MeetingFinalizer(None, tmp_path, lambda **_: None, lambda *_: None, artifact_store=SimpleNamespace())
    track = await finalizer._prepare_lossless_track(meeting_id, "system", chunks)

    observed_pcm: list[bytes] = []
    registered: list[tuple] = []

    class Store:
        @staticmethod
        def speaker_library_enabled():
            return True

        @staticmethod
        def detail(_mid):
            return {
                "segments": [
                    {"id": "s1", "speakerId": "spk-1", "source": "system", "startMs": 1_000, "endMs": 4_000},
                    {"id": "s2", "speakerId": "spk-2", "source": "system", "startMs": 6_000, "endMs": 10_000},
                    # Estimated times can lie behind the end of the recording.
                    {"id": "s3", "speakerId": "spk-3", "source": "system", "startMs": 13_000, "endMs": 16_000},
                ]
            }

        @staticmethod
        def register_speaker_embedding(*args, **kwargs):
            registered.append((args, kwargs))
            return {"profileId": f"prof-{args[1]}"}

        @staticmethod
        def save_speaker_profile_preview(*_args, **_kwargs):
            return True

    class Model:
        @staticmethod
        async def extract(path, start_ms, end_ms):
            assert start_ms == 0
            with wave.open(str(path), "rb") as r:
                assert (r.getnchannels(), r.getsampwidth(), r.getframerate()) == (1, 2, 16_000)
                data = r.readframes(r.getnframes())
            if not data:
                raise ValueError("no samples")
            observed_pcm.append(data)
            assert round(len(data) / 32) == end_ms
            return [0.5, 0.5]

    finalizer.store = Store()
    finalizer.speaker_model = Model()
    await finalizer._apply_speaker_intelligence(meeting_id, {"system": track})
    assert len(registered) == 2
    assert observed_pcm[0] == pcm[1_000 * 32 : 4_000 * 32]
    assert observed_pcm[1] == pcm[6_000 * 32 : 10_000 * 32]
    assert not list((tmp_path / ".runtime" / "voice-reprocess").glob("*"))


@pytest.mark.asyncio
async def test_the_preview_of_a_long_segment_comes_from_its_middle(tmp_path):
    finalizer = MeetingFinalizer(None, tmp_path, lambda **_: None, lambda *_: None, artifact_store=SimpleNamespace())
    voiceprints, previews = [], []

    async def extract_clips(clips):
        # Every sample is the second of the recording that it comes from.
        for _source, start_ms, duration_ms, target in clips:
            samples = array("h", (ms // 1_000 for ms in range(start_ms, start_ms + duration_ms) for _ in range(16)))
            with wave.open(str(target), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16_000)
                w.writeframes(samples.tobytes())

    class Model:
        @staticmethod
        async def extract(path, start_ms, _end_ms):
            with wave.open(str(path), "rb") as r:
                r.setpos(start_ms * 16)
                voiceprints.append(array("h", r.readframes(1))[0])
            return [0.5, 0.5]

    def save_preview(_profile_id, audio, **_kwargs):
        with wave.open(io.BytesIO(audio), "rb") as r:
            seconds = array("h", r.readframes(r.getnframes()))
            previews.append((seconds[0], seconds[-1]))

    segment = {"id": "s1", "speakerId": "spk-1", "source": "system", "startMs": 0, "endMs": 120_000}
    finalizer.store = SimpleNamespace(
        detail=lambda _mid: {"segments": [segment]},
        register_speaker_embedding=lambda *_a, **_k: {"profileId": "p"},
        save_speaker_profile_preview=save_preview,
    )
    finalizer.speaker_model = Model()
    finalizer._extract_pcm_clips = extract_clips
    track = SimpleNamespace(path=tmp_path / "system.flac", timeline_origin_ms=0)
    await finalizer._apply_speaker_intelligence("meeting", {"system": track})
    assert voiceprints == [0]
    assert previews == [(58, 61)]
