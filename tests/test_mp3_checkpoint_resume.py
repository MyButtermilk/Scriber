"""Verify whole-file results saved before MP3 timing used the complete frame clock."""

from unittest.mock import AsyncMock

import pytest

from src.audio_prepare import PreparedProviderAudio, ProviderAudioPreparationError
from src.core.provider_audio_formats import AudioInputFormat, AudioSelectionMode
from src.data.job_store import JobStore, JobType
from src.data.transcription_part_store import (
    TranscriptionCheckpointMismatch,
    TranscriptionPartOutcomeUnknown,
    source_sha256,
)
from src.file_transcription_parts import transcribe_mp3_parts
from src.openrouter_audio import AudioPartsManifest, AudioPartWindow
from src.runtime.media_tools import find_media_tool


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "vbr",
        "id3",
        "prepared",
        "wrong_path",
        "generated",
        "unsent",
        "changed_source",
        "changed_limits",
        "changed_shape",
        "changed_route",
        "unknown",
    ],
)
async def test_only_a_completed_original_with_the_same_source_and_request_can_use_a_legacy_duration(tmp_path, case):
    if case in {"wrong_path", "generated", "unsent"} and not find_media_tool("ffprobe"):
        pytest.skip("Revalidating this manifest requires ffprobe")
    source = tmp_path / "source.mp3"
    frame = b"\xff\xf3\x84\xc4" + bytes(188)
    half = b"\xff\xf3\x44\xc4" + bytes(92)
    # Both files contain 1,000 packets of 24 ms. Older estimates counted
    # a trailing ID3v1 tag as audio or applied the first bitrate throughout.
    source.write_bytes(frame * 1000 + b"TAG" + bytes(125) if case == "id3" else frame * 500 + half * 500)
    old_ms = 24_016 if case == "id3" else 18_000
    old = AudioPartsManifest(
        old_ms,
        source.stat().st_size,
        500_000,
        30_000,
        (AudioPartWindow(1, 1, 0, old_ms, 0, old_ms),),
        passthrough=True,
        overlap_ms=0,
        timestamp_tolerance_ms=0,
    )
    route = {"provider": "openrouter_stt", "model": "microsoft/mai-transcribe-2.5"}
    request_shape = {"language": "de"}
    result = {"text": "Already paid"}
    database = tmp_path / "jobs.sqlite"
    store = JobStore(database)
    job = store.enqueue(transcript_id="legacy", job_type=JobType.FILE)
    assert store.mark_running(job.id)

    def current_checkpoint():
        return store.transcription_checkpoint(
            job.id, source_digest=source_sha256(source), source_path=source, execution_route=route
        )

    upload = AsyncMock(side_effect=AssertionError("Resume must never replay this request"))
    try:
        checkpoint = current_checkpoint()
        await checkpoint.bind(manifest=old.to_dict(), request_shape=request_shape)
        if case != "unsent":
            await checkpoint.mark_started(1)
            if case != "unknown":
                await checkpoint.save_success(1, result)
        if case != "unknown":
            assert store.mark_canceled(job.id)
            store.close()
            store = JobStore(database)
            assert store.queue_checkpoint_resume(job.id, source_digest=source_sha256(source), expected_attempt=1)
            assert store.mark_running(job.id)
            if case == "changed_route":
                route["model"] = "microsoft/mai-transcribe-2"
            checkpoint = current_checkpoint()
        if case == "changed_source":
            # Keep both the length and the packet clock after the checkpoint
            # was opened. Only a content check can detect this replacement.
            source.write_bytes(source.read_bytes()[:-1] + b"\x01")
        if case == "changed_shape":
            request_shape["language"] = "en"
        prepared = None
        if case in {"prepared", "wrong_path", "generated"}:
            prepared = PreparedProviderAudio(
                path=source if case != "wrong_path" else tmp_path / "different.mp3",
                source_format=AudioInputFormat.MP3,
                selected_format=AudioInputFormat.MP3,
                selection_mode=AudioSelectionMode.ORIGINAL_PASSTHROUGH,
                implementation="original_passthrough",
                content_type="audio/mpeg",
                capability_id="fixture",
                capability_revision="1",
                byte_length=source.stat().st_size,
                generated=case == "generated",
            )
        request = transcribe_mp3_parts(
            source=source,
            provider=route["provider"],
            max_audio_bytes=500_001 if case == "changed_limits" else 500_000,
            max_duration_ms=30_000,
            request_shape=request_shape,
            checkpoint=checkpoint,
            transcribe=upload,
            prepared_audio=prepared,
        )
        if case in {"id3", "vbr", "prepared"}:
            assert await request == {**result, "_scriberChunkCount": 1}
            assert await checkpoint.load_manifest(request_shape=request_shape) == old.to_dict()
            assert await checkpoint.lookup(1) == result
        elif case == "unknown":
            with pytest.raises(TranscriptionPartOutcomeUnknown):
                await request
        elif case in {"changed_route", "changed_shape", "changed_source"}:
            with pytest.raises(TranscriptionCheckpointMismatch):
                await request
        else:
            with pytest.raises(ProviderAudioPreparationError):
                await request
        upload.assert_not_awaited()
    finally:
        store.close()
