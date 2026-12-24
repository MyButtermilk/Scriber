"""Both recorded sources are prepared side by side without leaving an encoder behind."""

from __future__ import annotations

import asyncio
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
