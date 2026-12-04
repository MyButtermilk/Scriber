import hashlib
from pathlib import Path

import pytest

from src import database
from src.data.meeting_store import MeetingCreate, MeetingStore
from src.meeting_audio_retention import compact_ready_meeting_audio, mix_covers_sources


@pytest.fixture
def ready(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "test.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Retention", consent_confirmed=True))
    mid = meeting["id"]
    root = tmp_path / "meetings"
    folder = root / mid
    (folder / "final").mkdir(parents=True)
    (folder / "audio/quarantine").mkdir(parents=True)
    with database._get_connection() as conn:
        # Only the ownership lookup is exercised here. The finalizer integration
        # tests commit the real canonical transcript before retirement.
        conn.execute("CREATE TABLE canonical_transcript_heads(transcript_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO canonical_transcript_heads VALUES (?)", (mid,))
        conn.execute("UPDATE meetings SET state='ready' WHERE id=?", (mid,))
    payload = b"OggS" + bytes(24) + b"OpusHead" + bytes(60)
    mix = folder / "final/playback.opus"
    mix.write_bytes(payload)
    manifest = dict(
        source="mixed",
        streamIndex=0,
        codec="opus",
        sampleRate=48000,
        channels=1,
        timelineOriginMs=0,
        durationMs=1000,
        sampleCount=16000,
        pcmSha256="a" * 64,
        equalityVerified=False,
    )
    for kind, filename in (("playback_mix", "playback.opus"), ("playback_system", "system.opus")):
        (folder / "final" / filename).write_bytes(payload)
        store.add_audio_asset(
            mid,
            kind=kind,
            relative_path=f"{mid}/final/{filename}",
            codec="opus",
            sample_rate=48000,
            channels=1,
            duration_ms=1000,
            byte_size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            track_manifest=[manifest],
        )
    recorded = folder / "audio/system-000000.wav"
    recorded.write_bytes(b"recorded")
    store.add_audio_chunk(
        mid,
        source="system",
        sequence=0,
        relative_path=f"{mid}/audio/{recorded.name}",
        started_at_ms=0,
        ended_at_ms=1000,
        sha256=hashlib.sha256(recorded.read_bytes()).hexdigest(),
    )
    yield store, root, mid
    database._close_all_connections()


def test_compaction_retries_after_unlink_failure_and_preserves_uncommitted_audio(ready, monkeypatch):
    store, root, mid = ready
    folder = root / mid
    canonical = folder / "audio/system-000000.wav"
    duplicate = folder / "audio/quarantine/system-000000.wav"
    duplicate.write_bytes(canonical.read_bytes())
    duplicate_partial = duplicate.with_name("system-000000.partial.wav")
    duplicate_partial.write_bytes(canonical.read_bytes())
    tail = duplicate.with_name("system-000001.wav")
    tail.write_bytes(b"recoverable extra audio")
    different = duplicate.with_name("system-000000-01234567.wav")
    different.write_bytes(b"distinct recording")
    protected = folder / "final/notes.wav"
    protected.write_bytes(b"outside owned filenames")
    work = folder / "final/system.work.flac"
    work.write_bytes(b"working audio")
    original_mix = (folder / "final/playback.opus").read_bytes()
    original_unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == work:
            raise PermissionError("locked file")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        assert not compact_ready_meeting_audio(store, root, mid)
    assert store.has_unpurged_audio_chunks(mid)
    assert compact_ready_meeting_audio(store, root, mid)
    assert compact_ready_meeting_audio(store, root, mid)
    assert [a["kind"] for a in store.audio_assets(mid)] == ["playback_mix"]
    assert (folder / "final/playback.opus").read_bytes() == original_mix
    assert not any(p.exists() for p in (canonical, duplicate, duplicate_partial, work, folder / "final/system.opus"))
    assert all(p.exists() for p in (tail, different, protected))
    assert not store.has_unpurged_audio_chunks(mid)


@pytest.mark.parametrize(
    "failure", ["corrupt", "missing_mix", "wrong_source", "truncated", "no_head", "failed", "path"]
)
def test_incomplete_or_unverified_mix_preserves_recording(ready, failure):
    store, root, mid = ready
    folder = root / mid
    mix = folder / "final/playback.opus"
    with database._get_connection() as conn:
        if failure == "corrupt":
            mix.write_bytes(bytes(mix.stat().st_size))
        elif failure == "missing_mix":
            mix.unlink()
        elif failure == "wrong_source":
            conn.execute("""UPDATE meeting_audio_assets SET track_manifest_json=replace(track_manifest_json,'mixed','microphone')
                            WHERE kind='playback_mix'""")
        elif failure == "truncated":
            conn.execute("UPDATE meeting_audio_chunks SET ended_at_ms=2000")
        elif failure == "no_head":
            conn.execute("DELETE FROM canonical_transcript_heads")
        elif failure == "failed":
            conn.execute("UPDATE meetings SET state='capture_failed'")
        elif failure == "path":
            conn.execute(
                "UPDATE meeting_audio_assets SET relative_path='../another/playback.opus' WHERE kind='playback_mix'"
            )
    assert not compact_ready_meeting_audio(store, root, mid)
    assert (folder / "audio/system-000000.wav").exists()
    assert (folder / "final/system.opus").exists()
    assert store.has_unpurged_audio_chunks(mid)


def test_legacy_track_with_leading_silence_exceeds_mix(ready):
    store, _, mid = ready
    mix = next(a for a in store.audio_assets(mid) if a["kind"] == "playback_mix")
    track = {"source": "system", "timelineOriginMs": 500, "durationMs": 900}
    archive = {"kind": "multitrack_flac", "durationMs": 900, "trackManifest": [track]}
    assert not mix_covers_sources(mix, [archive])
    track["timelineOriginMs"] = 100
    assert mix_covers_sources(mix, [archive])


def test_legacy_mix_cannot_retire_raw_voice_missing_from_middle_of_clean_track(ready):
    store, root, mid = ready
    for source, seq, start, end in (("microphone", 0, 0, 1000), ("mic_clean", 0, 0, 400), ("mic_clean", 2, 600, 1000)):
        store.add_audio_chunk(
            mid,
            source=source,
            sequence=seq,
            relative_path=f"{mid}/audio/{source}-{seq:06d}.wav",
            started_at_ms=start,
            ended_at_ms=end,
            sha256="d" * 64,
        )
    needed = store.required_microphone_sources(mid)
    assert needed == {"microphone"}
    assert not compact_ready_meeting_audio(store, root, mid)
    assert (root / mid / "audio/system-000000.wav").exists()
    mix = next(a for a in store.audio_assets(mid) if a["kind"] == "playback_mix")
    manifest = mix["trackManifest"]
    manifest[0]["inputSources"] = ["microphone", "system"]
    store.add_audio_asset(
        mid,
        kind="playback_mix",
        relative_path=mix["relativePath"],
        codec="opus",
        sample_rate=48000,
        channels=1,
        duration_ms=mix["durationMs"],
        byte_size=mix["byteSize"],
        sha256=mix["sha256"],
        track_manifest=manifest,
    )
    assert compact_ready_meeting_audio(store, root, mid)
