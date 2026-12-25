from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from src.data.transcript_artifact_store import (
    AlignmentQuality,
    ArtifactConflict,
    AttemptState,
    CanonicalSegmentDraft,
    RouteSnapshotDraft,
    SourceAssetState,
    StageUnit,
    TranscriptArtifactStore,
    UnsafeSnapshotValue,
)

SHA_A = "a" * 64
SHA_B = "b" * 64


def _matching_segment_ids(store: TranscriptArtifactStore, term: str) -> list[str]:
    rows = store._connect().execute(
        "SELECT segment_id FROM canonical_transcript_segments_fts WHERE canonical_transcript_segments_fts MATCH ?",
        (term,),
    )
    return [row["segment_id"] for row in rows]


def _create_legacy_database(db_path: Path, *transcript_ids: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE transcripts (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                preview TEXT NOT NULL DEFAULT '',
                duration TEXT NOT NULL DEFAULT '00:00',
                status TEXT NOT NULL DEFAULT 'processing',
                step TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.executemany(
            "INSERT INTO transcripts (id, title, content, updated_at) VALUES (?, ?, ?, ?)",
            [(item, f"Title {item}", "old projection", "2026-01-01T00:00:00+00:00") for item in transcript_ids],
        )


@pytest.fixture(scope="module")
def seeded_artifact_db(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Snapshot the two synthetic transcripts and their initialized schema."""
    db_path = tmp_path_factory.mktemp("artifact-schema") / "template.db"
    _create_legacy_database(db_path, "transcript-1", "transcript-2")
    with closing(TranscriptArtifactStore(db_path)) as store:
        busy, _, _ = store._connect().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert not busy
    return db_path.read_bytes()


@pytest.fixture
def artifact_store(tmp_path, seeded_artifact_db):
    db_path = tmp_path / "artifacts.db"
    db_path.write_bytes(seeded_artifact_db)
    with closing(TranscriptArtifactStore(db_path)) as store:
        yield store


def _route(workload: str = "file") -> RouteSnapshotDraft:
    return RouteSnapshotDraft(
        workload=workload,
        source_track="mix",
        provider="soniox_async",
        model="stt-async-v5",
        transport="webm_opus",
        language="de",
        response_shape="provider_segments",
        timestamp_mode="segment",
        diarization_mode="native_if_evidenced_else_local",
        parser_id="soniox-v5",
        parser_version="1",
        request_options={
            "speakerDiarizationRequested": True,
            "customVocabularySha256": SHA_A,
            "customVocabularyCount": 3,
            "providerRoute": "async_transcription",
            "audioInputFormat": "webm_opus",
            "providerAudioCapabilityId": ("soniox_async:async_transcription:stt-async-v5"),
            "providerAudioCapabilityRevision": "provider-audio-formats-v1",
            "audioInputFormatVerified": True,
            "apiKeyPresent": True,
            "secretDigest": SHA_B,
            "promptSha256": SHA_A,
            "contextBiasCount": 3,
        },
        local_worker_manifest={
            "workerVersion": "1.0.0",
            "workerSha256": SHA_A,
            "modelSha256": SHA_B,
        },
    )


def _advance_to_transcribing(
    store: TranscriptArtifactStore,
    *,
    transcript_id: str = "transcript-1",
    attempt_id: str | None = None,
):
    attempt = store.create_attempt(
        transcript_id=transcript_id,
        workload="file",
        attempt_id=attempt_id,
    )
    store.persist_route_snapshot(attempt.id, _route())
    attempt = store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.QUEUED,
        expected_version=attempt.state_version,
        new_state=AttemptState.RESOLVING_SOURCE,
    )
    attempt = store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.RESOLVING_SOURCE,
        expected_version=attempt.state_version,
        new_state=AttemptState.SOURCE_READY,
    )
    return store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.SOURCE_READY,
        expected_version=attempt.state_version,
        new_state=AttemptState.TRANSCRIBING,
    )


def _persist_stage(store: TranscriptArtifactStore, attempt):
    return store.persist_stage_result(
        attempt.id,
        expected_version=attempt.state_version,
        transcript_text="Guten Morgen. Nächster Punkt.",
        units=[
            StageUnit(
                source_track="mix",
                start_ms=0,
                end_ms=1200,
                text="Guten Morgen.",
                speaker_key=0,
                timing_origin="provider",
                speaker_origin="provider_native",
                alignment_quality=AlignmentQuality.PROVIDER_SEGMENT,
            ),
            StageUnit(
                source_track="mix",
                start_ms=1500,
                end_ms=2800,
                text="Nächster Punkt.",
                speaker_key=1,
                timing_origin="provider",
                speaker_origin="provider_native",
                alignment_quality=AlignmentQuality.PROVIDER_SEGMENT,
            ),
        ],
        evidence={
            "nativeSpeakerIntervals": 2,
            "wordTimingEvidence": False,
            "parserFixtureDigest": SHA_A,
        },
    )


def _advance_to_committing(store: TranscriptArtifactStore, attempt):
    attempt = store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.PROVIDER_RESULT_READY,
        expected_version=attempt.state_version,
        new_state=AttemptState.CANONICALIZING,
    )
    return store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.CANONICALIZING,
        expected_version=attempt.state_version,
        new_state=AttemptState.COMMITTING,
    )


def _segments(first_text: str = "Guten Morgen."):
    return [
        CanonicalSegmentDraft(
            source_track="mix",
            start_ms=0,
            end_ms=1200,
            text=first_text,
            speaker_key=0,
            timing_origin="provider",
            speaker_origin="provider_native",
            alignment_quality="provider_segment",
        ),
        CanonicalSegmentDraft(
            source_track="mix",
            start_ms=1500,
            end_ms=2800,
            text="Nächster Punkt.",
            speaker_key=1,
            timing_origin="provider",
            speaker_origin="provider_native",
            alignment_quality="provider_segment",
        ),
    ]


def _ready_commit(store: TranscriptArtifactStore, *, transcript_id="transcript-1", attempt_id=None):
    attempt = _advance_to_transcribing(store, transcript_id=transcript_id, attempt_id=attempt_id)
    _, attempt = _persist_stage(store, attempt)
    return _advance_to_committing(store, attempt)


def _prepare_tray_history(store: TranscriptArtifactStore) -> None:
    with sqlite3.connect(store._db_path) as conn:
        conn.execute("ALTER TABLE transcripts ADD COLUMN type TEXT DEFAULT 'mic'")
        conn.execute("ALTER TABLE transcripts ADD COLUMN date TEXT DEFAULT ''")
        conn.execute("ALTER TABLE transcripts ADD COLUMN created_at TEXT DEFAULT ''")


def test_tray_reads_current_canonical_head_instead_of_obsolete_projection(artifact_store):
    _prepare_tray_history(artifact_store)
    attempt = _ready_commit(artifact_store)
    result = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("UPDATE transcripts SET content = 'obsolete', preview = 'obsolete' WHERE id = 'transcript-1'")
    recent = artifact_store.list_recent_for_tray()["items"]
    assert [item["id"] for item in recent] == ["transcript-1"]
    assert recent[0]["preview"].startswith("Guten Morgen.")
    assert "obsolete" not in repr(recent)
    assert "content" not in recent[0]
    copied = artifact_store.read_for_tray_copy("transcript-1")
    assert copied["content"] == artifact_store.render_legacy_content(result.artifact.segments)


def test_tray_filters_before_limit_and_normalizes_bounded_preview_without_titles(artifact_store):
    _prepare_tray_history(artifact_store)
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.executemany(
            "INSERT INTO transcripts (id, status, content, created_at) VALUES (?, ?, ?, ?)",
            [(f"active-{index}", "processing", "partial", "2026-10-05") for index in range(30)],
        )
        conn.execute(
            "UPDATE transcripts SET status = 'completed', title = 'Live-Mikrofonaufnahme', "
            "content = ?, created_at = '2026-10-04' WHERE id = 'transcript-1'",
            ("  Ｈallo\r\n\tWelt\u202e\x00 <b>&Text</b> " + "😀" * 100,),
        )
        conn.execute("UPDATE transcripts SET status = 'completed', content = '' WHERE id = 'transcript-2'")
    items = artifact_store.list_recent_for_tray()["items"]
    assert len(items) == 2
    assert items[0]["preview"].startswith("Hallo Welt <b>&Text</b> ")
    assert len(items[0]["preview"]) == 72
    assert items[0]["preview"].endswith("…")
    assert items[1]["preview"] == ""
    assert items[1]["contentAvailable"] is False


def test_tray_copy_rereads_updates_and_rejects_unfinished_or_deleted_rows(artifact_store):
    _prepare_tray_history(artifact_store)
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("UPDATE transcripts SET status = 'completed', content = 'old text' WHERE id = 'transcript-1'")
    assert artifact_store.list_recent_for_tray()["items"][0]["preview"] == "old text"
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("UPDATE transcripts SET content = '  current\ntext  ' WHERE id = 'transcript-1'")
    assert artifact_store.read_for_tray_copy("transcript-1")["content"] == "  current\ntext  "
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("UPDATE transcripts SET status = 'processing' WHERE id = 'transcript-1'")
    assert artifact_store.read_for_tray_copy("transcript-1") == {
        "id": "transcript-1",
        "status": "processing",
        "content": "",
    }
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("DELETE FROM transcripts WHERE id = 'transcript-1'")
    assert artifact_store.read_for_tray_copy("transcript-1") is None


def test_tray_storage_failure_propagates_instead_of_looking_like_empty_history(artifact_store, monkeypatch):
    def unavailable():
        raise sqlite3.OperationalError("private storage failure")

    monkeypatch.setattr(artifact_store, "_connect", unavailable)
    with pytest.raises(sqlite3.OperationalError):
        artifact_store.list_recent_for_tray()
    with pytest.raises(sqlite3.OperationalError):
        artifact_store.read_for_tray_copy("transcript-1")


def test_tray_does_not_treat_a_long_empty_prefix_as_an_empty_transcript(artifact_store):
    _prepare_tray_history(artifact_store)
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcripts SET status = 'completed', content = ? WHERE id = 'transcript-1'",
            ("\n\t " * 1600 + "Later text",),
        )
    item = artifact_store.list_recent_for_tray()["items"][0]
    assert item["preview"] == "Later text"
    assert item["contentAvailable"] is True


@pytest.mark.parametrize("broken_head", ["missing", "mismatched"])
def test_tray_isolates_a_broken_head_but_copy_still_requires_the_selected_artifact(artifact_store, broken_head):
    _prepare_tray_history(artifact_store)
    attempt = _ready_commit(artifact_store)
    result = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("UPDATE transcripts SET content = 'stale projection' WHERE id = 'transcript-1'")
        conn.execute("UPDATE transcripts SET status = 'completed', content = 'Healthy text' WHERE id = 'transcript-2'")
        conn.execute("INSERT INTO transcripts (id, status, content) VALUES ('empty', 'completed', '')")
        if broken_head == "missing":
            conn.execute(
                "UPDATE canonical_transcript_heads SET artifact_id = 'missing-artifact' WHERE transcript_id = ?",
                ("transcript-1",),
            )
        else:
            conn.execute(
                "UPDATE canonical_transcript_artifacts SET transcript_id = 'transcript-2' WHERE id = ?",
                (result.artifact.id,),
            )
    from src.data.transcript_artifact_store import ArtifactNotFound

    recent = {item["id"]: item for item in artifact_store.list_recent_for_tray()["items"]}
    assert set(recent) == {"transcript-1", "transcript-2", "empty"}
    assert recent["transcript-1"]["contentAvailable"] is False
    assert recent["transcript-1"]["contentUnavailable"] is True
    assert recent["transcript-1"]["preview"] == ""
    assert recent["transcript-2"]["preview"] == "Healthy text"
    assert recent["transcript-2"]["contentAvailable"] is True
    assert recent["transcript-2"]["contentUnavailable"] is False
    assert recent["empty"]["preview"] == ""
    assert recent["empty"]["contentAvailable"] is False
    assert recent["empty"]["contentUnavailable"] is False
    assert "stale projection" not in repr(recent)
    with pytest.raises(ArtifactNotFound):
        artifact_store.read_for_tray_copy("transcript-1")
    assert artifact_store._connect().in_transaction is False
    assert artifact_store.read_for_tray_copy("transcript-2")["content"] == "Healthy text"


def test_tray_read_snapshot_remains_consistent_when_a_writer_deletes_the_row(artifact_store, monkeypatch):
    _prepare_tray_history(artifact_store)
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("UPDATE transcripts SET status = 'completed', content = 'snapshot text' WHERE id = 'transcript-1'")
    read_content = artifact_store._tray_content
    deleted = False

    def deleting_read(conn, transcript_id, *, preview):
        nonlocal deleted
        if not deleted:
            deleted = True
            with sqlite3.connect(artifact_store._db_path) as writer:
                writer.execute("DELETE FROM transcripts WHERE id = ?", (transcript_id,))
        return read_content(conn, transcript_id, preview=preview)

    monkeypatch.setattr(artifact_store, "_tray_content", deleting_read)
    assert artifact_store.list_recent_for_tray()["items"][0]["preview"] == "snapshot text"
    assert artifact_store.read_for_tray_copy("transcript-1") is None


def test_schema_migrations_are_additive_and_idempotent(tmp_path):
    db_path = tmp_path / "schema.db"
    _create_legacy_database(db_path, "t")
    first = TranscriptArtifactStore(db_path)
    first.init_schema()
    first.close()
    second = TranscriptArtifactStore(db_path)
    second.init_schema()
    second.close()

    with sqlite3.connect(db_path) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        assert {
            "transcription_route_snapshots",
            "transcription_attempts",
            "transcription_stage_results",
            "transcription_track_stage_results",
            "transcription_track_derivations",
            "canonical_transcript_artifacts",
            "canonical_transcript_segments",
            "canonical_transcript_heads",
            "canonical_artifact_inputs",
            "canonical_transcript_segments_fts",
            "transcript_source_assets",
        }.issubset(tables)
        assert conn.execute("SELECT content FROM transcripts WHERE id = 't'").fetchone()[0] == "old projection"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("apiKey", "synthetic-secret-value"),
        ("authorization", "Bearer abcdefghijklmnop"),
        ("signedUrl", "https://storage.invalid/source?signature=secret"),
        ("customVocabulary", ["private customer name"]),
        ("phraseList", ["private customer name"]),
        ("contextBias", ["private customer name"]),
        ("terms", ["private customer name"]),
        ("prompt", "Transcribe private customer name accurately"),
        ("promptText", "Transcribe private customer name accurately"),
        ("modelPath", "C:/Users/Alexander/private/model.onnx"),
        ("modelFile", "models/private/model.onnx"),
        ("sourceUrl", "file:///C:/private/source.wav"),
    ],
)
def test_route_snapshot_rejects_secret_url_vocabulary_and_path_fields(artifact_store, field, value):
    attempt = artifact_store.create_attempt(transcript_id="transcript-1", workload="file")
    safe = _route()
    draft = RouteSnapshotDraft(
        **{
            **safe.__dict__,
            "request_options": {**safe.request_options, field: value},
        }
    )

    with pytest.raises(UnsafeSnapshotValue):
        artifact_store.persist_route_snapshot(attempt.id, draft)

    with sqlite3.connect(artifact_store._db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM transcription_route_snapshots").fetchone()[0] == 0


def test_route_snapshot_allows_only_digest_presence_and_count_secret_metadata(artifact_store):
    attempt = artifact_store.create_attempt(transcript_id="transcript-1", workload="file")
    snapshot = artifact_store.persist_route_snapshot(attempt.id, _route())
    assert snapshot.request_options["customVocabularySha256"] == SHA_A
    assert snapshot.request_options["providerRoute"] == "async_transcription"
    assert snapshot.request_options["audioInputFormat"] == "webm_opus"
    assert snapshot.request_options["providerAudioCapabilityRevision"] == "provider-audio-formats-v1"
    assert snapshot.request_options["apiKeyPresent"] is True
    assert snapshot.request_options["secretDigest"] == SHA_B

    assert artifact_store.get_route_snapshot(attempt.id) == snapshot


def test_route_snapshot_is_immutable_but_identical_retry_is_idempotent(artifact_store):
    attempt = artifact_store.create_attempt(transcript_id="transcript-1", workload="file")
    first = artifact_store.persist_route_snapshot(attempt.id, _route(), snapshot_id="route-a")
    retry = artifact_store.persist_route_snapshot(attempt.id, _route(), snapshot_id="route-b")
    assert retry == first

    changed = RouteSnapshotDraft(**{**_route().__dict__, "model": "another-model"})
    with pytest.raises(ArtifactConflict, match="immutable"):
        artifact_store.persist_route_snapshot(attempt.id, changed)


def test_transcribing_requires_a_frozen_checksum_valid_route_snapshot(artifact_store):
    attempt = artifact_store.create_attempt(transcript_id="transcript-1", workload="file")
    attempt = artifact_store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.QUEUED,
        expected_version=attempt.state_version,
        new_state=AttemptState.RESOLVING_SOURCE,
    )
    attempt = artifact_store.transition_attempt(
        attempt.id,
        expected_state=AttemptState.RESOLVING_SOURCE,
        expected_version=attempt.state_version,
        new_state=AttemptState.SOURCE_READY,
    )
    with pytest.raises(ArtifactConflict, match="snapshot"):
        artifact_store.transition_attempt(
            attempt.id,
            expected_state=AttemptState.SOURCE_READY,
            expected_version=attempt.state_version,
            new_state=AttemptState.TRANSCRIBING,
        )
    assert artifact_store.require_attempt(attempt.id).state == AttemptState.SOURCE_READY


def test_new_snapshot_after_transcribing_is_rejected_but_existing_retry_is_idempotent(
    artifact_store,
):
    attempt = _advance_to_transcribing(artifact_store, attempt_id="existing-snapshot")
    existing = artifact_store.get_route_snapshot(attempt.id)
    assert artifact_store.persist_route_snapshot(attempt.id, _route()) == existing

    invalid = artifact_store.create_attempt(transcript_id="transcript-2", workload="file", attempt_id="late-snapshot")
    # The public state machine can no longer create this invalid state; emulate a
    # legacy/pre-migration row to prove the snapshot writer still refuses it.
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcription_attempts SET state = ? WHERE id = ?",
            (AttemptState.TRANSCRIBING.value, invalid.id),
        )
    with pytest.raises(ArtifactConflict, match="before.*transcribing"):
        artifact_store.persist_route_snapshot(invalid.id, _route())


def test_attempt_transition_is_versioned_compare_and_swap_under_concurrency(tmp_path):
    db_path = tmp_path / "attempt-cas.db"
    _create_legacy_database(db_path, "transcript-1")
    first_store = TranscriptArtifactStore(db_path)
    second_store = TranscriptArtifactStore(db_path)
    attempt = first_store.create_attempt(transcript_id="transcript-1", workload="file", attempt_id="attempt-cas")
    barrier = Barrier(2)

    def advance(store):
        barrier.wait()
        try:
            return store.transition_attempt(
                attempt.id,
                expected_state=AttemptState.QUEUED,
                expected_version=0,
                new_state=AttemptState.RESOLVING_SOURCE,
            ).state
        except ArtifactConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(advance, (first_store, second_store)))

    assert outcomes.count(AttemptState.RESOLVING_SOURCE) == 1
    assert outcomes.count("conflict") == 1
    assert first_store.require_attempt(attempt.id).state_version == 1
    first_store.close()
    second_store.close()


def test_attempt_lease_blocks_other_owner_and_expired_lease_can_be_taken_over(artifact_store):
    attempt = artifact_store.create_attempt(transcript_id="transcript-1", workload="file")
    leased = artifact_store.acquire_attempt_lease(attempt.id, owner="worker-a", expected_version=0, ttl_seconds=60)
    with pytest.raises(ArtifactConflict, match="owned"):
        artifact_store.acquire_attempt_lease(
            attempt.id,
            owner="worker-b",
            expected_version=leased.state_version,
            ttl_seconds=60,
        )

    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcription_attempts SET lease_expires_at = ? WHERE id = ?",
            (past, attempt.id),
        )
    takeover = artifact_store.acquire_attempt_lease(
        attempt.id,
        owner="worker-b",
        expected_version=leased.state_version,
        ttl_seconds=60,
    )
    assert takeover.lease_owner == "worker-b"
    assert takeover.state_version == leased.state_version + 1
    released = artifact_store.release_attempt_lease(
        attempt.id, owner="worker-b", expected_version=takeover.state_version
    )
    assert released.lease_owner == ""
    assert released.lease_expires_at == ""
    assert released.state_version == takeover.state_version + 1


def test_attempt_lease_heartbeat_preserves_state_version(artifact_store):
    attempt = artifact_store.create_attempt(transcript_id="transcript-1", workload="file")
    leased = artifact_store.acquire_attempt_lease(attempt.id, owner="worker-a", expected_version=0, ttl_seconds=30)
    renewed = artifact_store.renew_attempt_lease(
        attempt.id,
        owner="worker-a",
        expected_version=leased.state_version,
        ttl_seconds=90,
    )
    assert renewed.state_version == leased.state_version
    assert renewed.lease_expires_at > leased.lease_expires_at
    with pytest.raises(ArtifactConflict, match="renewal CAS"):
        artifact_store.renew_attempt_lease(
            attempt.id,
            owner="worker-b",
            expected_version=leased.state_version,
            ttl_seconds=90,
        )


def test_new_stage_reuses_validated_units_without_decoding_sqlite_copy(artifact_store, monkeypatch):
    attempt = _advance_to_transcribing(artifact_store)
    with monkeypatch.context() as patch:

        def unexpected_read(*_args):
            pytest.fail("A freshly validated result should not be decoded a second time")

        patch.setattr(artifact_store, "_stage_from_row", unexpected_read)
        stage, updated = _persist_stage(artifact_store, attempt)

    assert stage == artifact_store.get_stage_result(attempt.id)
    assert updated == artifact_store.get_attempt(attempt.id)


def test_stage_result_and_speaker_zero_survive_restart_without_provider_rerun(tmp_path):
    db_path = tmp_path / "recovery.db"
    _create_legacy_database(db_path, "transcript-1")
    store = TranscriptArtifactStore(db_path)
    attempt = _advance_to_transcribing(store)
    stage, attempt = _persist_stage(store, attempt)
    # Retrying after an ambiguous response returns the immutable row and does not
    # advance the attempt a second time.
    retry, retry_attempt = _persist_stage(store, attempt)
    assert retry == stage
    assert retry_attempt.state_version == attempt.state_version
    store.close()

    reopened = TranscriptArtifactStore(db_path)
    assert reopened.latest_recoverable_for_transcript("transcript-1").attempt.id == attempt.id
    assert reopened.latest_recoverable_for_transcript("transcript-2") is None
    bundle = reopened.claim_recovery_bundle(
        attempt.id,
        owner="recovery-worker",
        expected_version=attempt.state_version,
    )
    assert bundle.attempt.state == AttemptState.PROVIDER_RESULT_READY
    assert bundle.attempt.lease_owner == "recovery-worker"
    assert bundle.stage_result.id == stage.id
    assert bundle.stage_result.units[0].speaker_key == "0"
    assert bundle.route_snapshot.model == "stt-async-v5"
    assert reopened.latest_recoverable_for_transcript("transcript-1") is None
    reopened.close()


def test_track_stage_results_checkpoint_each_meeting_track_without_advancing_attempt(
    artifact_store,
):
    attempt = _advance_to_transcribing(artifact_store)
    mic = artifact_store.persist_track_stage_result(
        attempt.id,
        source_track="microphone",
        expected_version=attempt.state_version,
        transcript_text="Ich sende das Protokoll.",
        units=[StageUnit("microphone", 0, 800, "Ich sende das Protokoll.")],
        evidence={"nativeSpeakerEvidence": False},
    )
    assert mic.source_track == "microphone"
    assert artifact_store.require_attempt(attempt.id).state == AttemptState.TRANSCRIBING
    system = artifact_store.persist_track_stage_result(
        attempt.id,
        source_track="system",
        expected_version=attempt.state_version,
        transcript_text="Danke.",
        units=[StageUnit("system", 900, 1_200, "Danke.", speaker_key=0)],
        evidence={"nativeSpeakerEvidence": True},
    )
    assert [item.source_track for item in artifact_store.list_track_stage_results(attempt.id)] == [
        "microphone",
        "system",
    ]
    retry = artifact_store.persist_track_stage_result(
        attempt.id,
        source_track="system",
        expected_version=attempt.state_version,
        transcript_text="Danke.",
        units=[StageUnit("system", 900, 1_200, "Danke.", speaker_key=0)],
        evidence={"nativeSpeakerEvidence": True},
    )
    assert retry == system

    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcription_attempts SET lease_owner = 'dead', lease_expires_at = ? WHERE id = ?",
            (past, attempt.id),
        )
    resumable = artifact_store.latest_resumable_track_attempt("transcript-1")
    assert resumable is not None
    assert resumable.attempt.id == attempt.id
    assert {item.id for item in resumable.track_results} == {mic.id, system.id}


def test_local_track_derivation_is_immutable_and_recovery_bound_to_parent(
    artifact_store,
):
    attempt = _advance_to_transcribing(artifact_store)
    system = artifact_store.persist_track_stage_result(
        attempt.id,
        source_track="system",
        expected_version=attempt.state_version,
        transcript_text="Guten Morgen.",
        units=[StageUnit("system", 100, 900, "Guten Morgen.")],
        evidence={"nativeSpeakerEvidence": False},
    )
    units = [
        StageUnit(
            "system",
            100,
            900,
            "Guten Morgen.",
            speaker_key="local-1",
            speaker_label="Speaker 1",
            speaker_origin="local_diarization",
            alignment_quality=AlignmentQuality.EXACT_WORD,
        )
    ]
    derived = artifact_store.persist_track_derivation(
        attempt.id,
        parent_stage_result_id=system.id,
        source_track="system",
        derivation_kind="local_speaker_diarization",
        expected_version=attempt.state_version,
        units=units,
        evidence={
            "engine": "sherpa-onnx",
            "parentStageResultSha256": system.result_sha256,
            "segmentCount": 1,
        },
    )
    retry = artifact_store.persist_track_derivation(
        attempt.id,
        parent_stage_result_id=system.id,
        source_track="system",
        derivation_kind="local_speaker_diarization",
        expected_version=attempt.state_version,
        units=units,
        evidence={
            "engine": "sherpa-onnx",
            "parentStageResultSha256": system.result_sha256,
            "segmentCount": 1,
        },
    )
    assert retry == derived
    with pytest.raises(ArtifactConflict, match="immutable"):
        artifact_store.persist_track_derivation(
            attempt.id,
            parent_stage_result_id=system.id,
            source_track="system",
            derivation_kind="local_speaker_diarization",
            expected_version=attempt.state_version,
            units=[StageUnit("system", 100, 900, "Changed")],
            evidence={"engine": "sherpa-onnx"},
        )

    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcription_attempts SET lease_owner = 'dead', lease_expires_at = ? WHERE id = ?",
            (past, attempt.id),
        )
    resumable = artifact_store.latest_resumable_track_attempt("transcript-1")
    assert resumable is not None
    assert resumable.track_derivations == (derived,)

    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcription_track_derivations "
            "SET units_json = replace(units_json, 'Guten Morgen.', 'Manipuliert.') "
            "WHERE id = ?",
            (derived.id,),
        )
    with pytest.raises(ArtifactConflict, match="checksum"):
        artifact_store.list_track_derivations(attempt.id)


def test_stage_result_rejects_secret_evidence_before_it_is_persisted(artifact_store):
    attempt = _advance_to_transcribing(artifact_store)
    with pytest.raises(UnsafeSnapshotValue):
        artifact_store.persist_stage_result(
            attempt.id,
            expected_version=attempt.state_version,
            transcript_text="Text",
            units=[StageUnit("mix", 0, 1, "Text")],
            evidence={"apiKey": "synthetic-secret-must-never-enter-sqlite"},
        )
    assert artifact_store.require_attempt(attempt.id).state == AttemptState.TRANSCRIBING


def test_recovery_refuses_a_corrupted_normalized_stage_result(artifact_store):
    attempt = _advance_to_transcribing(artifact_store)
    _, attempt = _persist_stage(artifact_store, attempt)
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute(
            "UPDATE transcription_stage_results SET transcript_text = 'tampered' WHERE attempt_id = ?",
            (attempt.id,),
        )

    with pytest.raises(ArtifactConflict, match="checksum"):
        artifact_store.get_recovery_bundle(attempt.id)


def _prepare_summary_index(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("ALTER TABLE transcripts ADD COLUMN summary TEXT DEFAULT ''")
        conn.execute("ALTER TABLE transcripts ADD COLUMN summary_format TEXT DEFAULT 'html'")
        conn.execute("ALTER TABLE transcripts ADD COLUMN channel TEXT DEFAULT ''")
        conn.execute("CREATE VIRTUAL TABLE transcripts_fts USING fts5(id UNINDEXED, title, content, summary, channel)")
        conn.execute(
            "UPDATE transcripts SET summary = ? WHERE id = 'transcript-1'",
            ('<p title="HiddenMarker">VisibleMarker</p>',),
        )
        conn.execute("INSERT INTO transcripts_fts(rowid, id, content) SELECT rowid, id, content FROM transcripts")


def test_canonical_commit_preserves_active_reader_on_reused_connection(artifact_store):
    conn = artifact_store._connect()
    _prepare_summary_index(conn)
    attempts = [_ready_commit(artifact_store, transcript_id=f"transcript-{i}") for i in (1, 2)]
    # Keep an unrelated SELECT active on this same worker across both commits.
    # SQLite allows defining a new function here, but refuses replacing it.
    with closing(
        conn.execute("SELECT transcript_id FROM transcription_route_snapshots ORDER BY transcript_id")
    ) as rows:
        assert rows.fetchone()[0] == "transcript-1"
        for attempt in attempts:
            result = artifact_store.commit_canonical_artifact(
                attempt.id,
                expected_attempt_version=attempt.state_version,
                expected_head_generation=0,
                segments=_segments(),
                duration="00:03",
            )
            assert result.committed
        assert rows.fetchone()[0] == "transcript-2"
    indexed = conn.execute("SELECT id, summary FROM transcripts_fts WHERE transcripts_fts MATCH 'Morgen'").fetchall()
    assert dict(indexed) == {"transcript-1": "VisibleMarker", "transcript-2": ""}


def test_summary_function_is_ready_on_each_worker_and_after_reopen(artifact_store):
    def read_visible_summary():
        return (
            artifact_store._connect()
            .execute("SELECT scriber_summary_text(?, 'html')", ('<p title="HiddenMarker">VisibleMarker</p>',))
            .fetchone()[0]
        )

    with ThreadPoolExecutor(max_workers=1) as worker:
        for _ in range(2):
            assert read_visible_summary() == "VisibleMarker"
            assert worker.submit(read_visible_summary).result(timeout=5) == "VisibleMarker"
            artifact_store.close()


def test_canonical_commit_indexes_only_visible_summary_and_reuses_prepared_segments(artifact_store):
    conn = artifact_store._connect()
    _prepare_summary_index(conn)
    attempt = _ready_commit(artifact_store)
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        result = artifact_store.commit_canonical_artifact(
            attempt.id,
            expected_attempt_version=attempt.state_version,
            expected_head_generation=0,
            segments=_segments(),
            duration="00:03",
        )
    finally:
        conn.set_trace_callback(None)
    assert (
        conn.execute("SELECT summary FROM transcripts_fts WHERE id = 'transcript-1'").fetchone()[0] == "VisibleMarker"
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM transcripts_fts WHERE transcripts_fts MATCH 'HiddenMarker'").fetchone()[0]
        == 0
    )
    assert (
        conn.execute("SELECT content FROM transcripts_fts WHERE id = 'transcript-2'").fetchone()[0] == "old projection"
    )
    assert not any("DELETE FROM transcripts_fts WHERE id" in sql for sql in statements)
    assert not any("SELECT * FROM canonical_transcript_segments WHERE artifact_id" in sql for sql in statements)
    assert result.artifact == artifact_store.get_artifact(result.artifact.id)
    assert result.head == artifact_store.get_head("transcript-1")


def test_canonical_commit_updates_head_attempt_and_legacy_projection_atomically(artifact_store):
    attempt = _ready_commit(artifact_store)
    result = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    assert result.committed is True
    assert result.superseded is False
    assert result.head.generation == 1
    assert result.attempt.state == AttemptState.COMPLETED
    assert result.artifact.segments[0].speaker_key == "0"
    assert result.artifact.segments[0].duration_ms == 1200

    with sqlite3.connect(artifact_store._db_path) as conn:
        content, duration, status = conn.execute(
            "SELECT content, duration, status FROM transcripts WHERE id = 'transcript-1'"
        ).fetchone()
        assert "[0:00] Speaker 0: Guten Morgen." in content
        assert duration == "00:03"
        assert status == "completed"
        assert conn.execute("SELECT COUNT(*) FROM canonical_artifact_inputs").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_segments_fts").fetchone()[0] == 2

    assert _matching_segment_ids(artifact_store, "nächster") == [result.artifact.segments[1].segment_id]


def test_completion_evidence_reads_only_current_head_metadata(artifact_store):
    attempt = _ready_commit(artifact_store)
    artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    expected = artifact_store.get_stage_result(attempt.id).evidence
    reads = []

    def observe(action, table, column, _db, _trigger):
        if action == sqlite3.SQLITE_READ:
            reads.append((table, column))
        return sqlite3.SQLITE_OK

    conn = artifact_store._connect()
    conn.set_authorizer(observe)
    try:
        assert artifact_store.get_completion_evidence("transcript-1") == expected
        assert artifact_store.get_completion_evidence("transcript-2") == {}
    finally:
        conn.set_authorizer(None)
    assert ("transcription_stage_results", "evidence_json") in reads
    assert not any(
        table == "canonical_transcript_segments" or key in {"units_json", "transcript_text"} for table, key in reads
    )


def test_completed_projection_duration_promotion_is_exact_and_monotonic(artifact_store):
    attempt = _ready_commit(artifact_store)
    result = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="--:--",
    )
    assert result.artifact is not None
    assert (
        artifact_store.promote_completed_projection_duration(
            "transcript-1",
            expected_attempt_id=attempt.id,
            expected_artifact_id="wrong-artifact",
            duration="00:03",
        )
        is False
    )
    assert artifact_store.promote_completed_projection_duration(
        "transcript-1",
        expected_attempt_id=attempt.id,
        expected_artifact_id=result.artifact.id,
        duration="00:03",
    )
    assert artifact_store.promote_completed_projection_duration(
        "transcript-1",
        expected_attempt_id=attempt.id,
        expected_artifact_id=result.artifact.id,
        duration="00:04",
    )

    with sqlite3.connect(artifact_store._db_path) as conn:
        assert conn.execute("SELECT duration FROM transcripts WHERE id = 'transcript-1'").fetchone()[0] == "00:03"
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_artifacts").fetchone()[0] == 1
        assert conn.execute("SELECT artifact_id FROM canonical_transcript_heads").fetchone()[0] == result.artifact.id


def test_canonical_fts_migration_restores_rowid_parity_and_indexed_integrity_lookup(
    artifact_store,
):
    attempt = _ready_commit(artifact_store)
    result = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    conn = artifact_store._connect()
    conn.executescript(
        """
        DROP TRIGGER trg_canonical_segment_fts_delete;
        DROP TABLE canonical_transcript_segments_fts;
        CREATE VIRTUAL TABLE canonical_transcript_segments_fts USING fts5(
            artifact_id UNINDEXED, segment_id UNINDEXED, text, speaker_label, source_track
        );
        INSERT INTO canonical_transcript_segments_fts(
            rowid,artifact_id,segment_id,text,speaker_label,source_track
        ) SELECT rowid+100,artifact_id,segment_id,text,speaker_label,source_track
          FROM canonical_transcript_segments;
        """
    )
    conn.execute(
        """UPDATE transcript_artifact_store_metadata SET value='1'
           WHERE key='canonical_segments_fts_schema_version'"""
    )
    conn.commit()

    migrated = TranscriptArtifactStore(artifact_store._db_path)
    try:
        parity = (
            migrated._connect()
            .execute(
                """SELECT COUNT(*) FROM canonical_transcript_segments s
               JOIN canonical_transcript_segments_fts f ON f.rowid=s.rowid"""
            )
            .fetchone()[0]
        )
        plan = (
            migrated._connect()
            .execute(
                """EXPLAIN QUERY PLAN SELECT 1 FROM canonical_transcript_segments s
               LEFT JOIN canonical_transcript_segments_fts f ON f.rowid=s.rowid
               WHERE f.rowid IS NULL LIMIT 1"""
            )
            .fetchall()
        )
        trigger_sql = (
            migrated._connect()
            .execute("SELECT sql FROM sqlite_master WHERE name='trg_canonical_segment_fts_delete'")
            .fetchone()[0]
        )
        matches = _matching_segment_ids(migrated, "nächster")
    finally:
        migrated.close()

    assert parity == len(result.artifact.segments)
    assert "rowid=OLD.rowid" in trigger_sql.replace(" ", "")
    assert any("VIRTUAL TABLE INDEX 0:=" in row[3] for row in plan)
    assert len(matches) == 1


def test_canonical_commit_retry_is_idempotent(artifact_store):
    attempt = _ready_commit(artifact_store)
    first = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
        artifact_id="artifact-one",
    )
    retry = artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
        artifact_id="ignored-retry-id",
    )
    assert retry.artifact.id == first.artifact.id
    assert retry.head == first.head
    with sqlite3.connect(artifact_store._db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_artifacts").fetchone()[0] == 1


def test_transcript_cascade_removes_canonical_segment_search_rows(artifact_store):
    attempt = _ready_commit(artifact_store)
    artifact_store.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    with sqlite3.connect(artifact_store._db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM transcripts WHERE id = 'transcript-1'")
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_segments_fts").fetchone()[0] == 0


def test_concurrent_same_generation_commit_has_one_winner_and_supersedes_stale_loser(tmp_path):
    db_path = tmp_path / "head-cas.db"
    _create_legacy_database(db_path, "transcript-1")
    setup = TranscriptArtifactStore(db_path)
    first = _ready_commit(setup, attempt_id="attempt-a")
    second = _ready_commit(setup, attempt_id="attempt-b")
    assert first.expected_head_generation == second.expected_head_generation == 0
    setup.close()
    first_store = TranscriptArtifactStore(db_path)
    second_store = TranscriptArtifactStore(db_path)
    barrier = Barrier(2)

    def commit(store, attempt, artifact_id):
        barrier.wait()
        return store.commit_canonical_artifact(
            attempt.id,
            expected_attempt_version=attempt.state_version,
            expected_head_generation=0,
            segments=_segments(),
            duration="00:03",
            artifact_id=artifact_id,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(commit, first_store, first, "artifact-a"),
            pool.submit(commit, second_store, second, "artifact-b"),
        ]
        results = [future.result() for future in futures]

    assert sum(item.committed for item in results) == 1
    assert sum(item.superseded for item in results) == 1
    assert {item.attempt.state for item in results} == {
        AttemptState.COMPLETED,
        AttemptState.SUPERSEDED,
    }
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_artifacts").fetchone()[0] == 1
        assert conn.execute("SELECT generation FROM canonical_transcript_heads").fetchone()[0] == 1
    first_store.close()
    second_store.close()


def test_segment_ids_exclude_artifact_version_and_normalize_unicode_whitespace(artifact_store):
    first_attempt = _ready_commit(artifact_store, attempt_id="stable-a")
    first = artifact_store.commit_canonical_artifact(
        first_attempt.id,
        expected_attempt_version=first_attempt.state_version,
        expected_head_generation=0,
        segments=_segments("Café   Morgen."),
        duration="00:03",
    )
    second_attempt = _ready_commit(artifact_store, attempt_id="stable-b")
    second = artifact_store.commit_canonical_artifact(
        second_attempt.id,
        expected_attempt_version=second_attempt.state_version,
        expected_head_generation=1,
        segments=_segments("Cafe\u0301 Morgen."),
        duration="00:03",
    )
    assert first.artifact.generation == 1
    assert second.artifact.generation == 2
    assert [item.segment_id for item in first.artifact.segments] == [
        item.segment_id for item in second.artifact.segments
    ]


def test_duplicate_segment_collision_uses_occurrence_index_not_artifact_version(artifact_store):
    duplicate = _segments()[:1] * 2
    first = TranscriptArtifactStore.build_stable_segments(
        transcript_id="transcript-1", artifact_id="a", segments=duplicate
    )
    second = TranscriptArtifactStore.build_stable_segments(
        transcript_id="transcript-1", artifact_id="b", segments=duplicate
    )
    assert first[0].segment_id != first[1].segment_id
    assert [item.segment_id for item in first] == [item.segment_id for item in second]
    assert [item.occurrence_index for item in first] == [0, 1]


def test_fault_after_artifact_insert_rolls_back_head_projection_and_attempt(tmp_path):
    db_path = tmp_path / "rollback.db"
    _create_legacy_database(db_path, "transcript-1")

    def fail_after_rows(name, _conn):
        if name == "after_artifact_rows":
            raise RuntimeError("injected crash")

    store = TranscriptArtifactStore(db_path, fault_injector=fail_after_rows)
    attempt = _ready_commit(store)
    with pytest.raises(RuntimeError, match="injected crash"):
        store.commit_canonical_artifact(
            attempt.id,
            expected_attempt_version=attempt.state_version,
            expected_head_generation=0,
            segments=_segments(),
            duration="00:03",
        )
    store.close()

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_heads").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_segments_fts").fetchone()[0] == 0
        assert conn.execute("SELECT content FROM transcripts").fetchone()[0] == "old projection"
        assert (
            conn.execute("SELECT state FROM transcription_attempts WHERE id = ?", (attempt.id,)).fetchone()[0]
            == AttemptState.COMMITTING.value
        )

    recovered = TranscriptArtifactStore(db_path)
    result = recovered.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=0,
        segments=_segments(),
        duration="00:03",
    )
    assert result.committed
    recovered.close()


def test_source_asset_requires_durable_purge_pending_before_purged_and_hides_path(
    artifact_store,
):
    asset = artifact_store.add_source_asset(
        transcript_id="transcript-1",
        source_track="mix",
        asset_kind="uploaded_audio",
        purpose="processing_only",
        relative_path="jobs/file-1/source/audio.webm",
        sha256=SHA_A,
        byte_count=12345,
        asset_id="asset-1",
    )
    assert asset.state == SourceAssetState.AVAILABLE
    assert artifact_store.list_source_assets("transcript-1") == (asset,)
    assert "relativePath" not in asset.to_public()
    assert "jobs/file-1" not in str(asset.to_public())

    with pytest.raises(ArtifactConflict):
        artifact_store.mark_source_asset_purged(
            asset.id, expected_version=asset.state_version, tombstone_reason="retention"
        )
    pending = artifact_store.mark_source_asset_purge_pending(asset.id, expected_version=asset.state_version)
    assert artifact_store.list_source_assets_by_state(SourceAssetState.PURGE_PENDING, purpose="processing_only") == (
        pending,
    )
    assert artifact_store.list_source_assets_by_state(SourceAssetState.PURGE_PENDING, purpose="retained") == ()
    purged = artifact_store.mark_source_asset_purged(
        asset.id,
        expected_version=pending.state_version,
        tombstone_reason="canonical_commit_archive_verified",
    )
    assert purged.state == SourceAssetState.PURGED
    assert purged.relative_path == ""
    assert purged.tombstone_reason == "canonical_commit_archive_verified"
    assert purged.purged_at
    assert artifact_store.list_source_assets_by_state(SourceAssetState.PURGE_PENDING) == ()


@pytest.mark.parametrize(
    "path",
    [
        "C:/Users/person/source.wav",
        "C:private-source.wav",
        "C:\\Users\\person\\source.wav",
        "/home/person/source.wav",
        "../outside.wav",
        "assets/../../outside.wav",
        "assets/source\x00.wav",
        "https://storage.invalid/source.wav",
    ],
)
def test_source_assets_reject_absolute_or_escaping_local_paths(artifact_store, path):
    with pytest.raises(ValueError, match="relative|normalized|NUL|drive|UNC"):
        artifact_store.add_source_asset(
            transcript_id="transcript-1",
            source_track="mix",
            asset_kind="source",
            purpose="processing_only",
            relative_path=path,
            sha256=SHA_A,
            byte_count=1,
        )


def test_search_index_check_runs_on_request_and_repairs_drift(artifact_store):
    conn = artifact_store._connect()
    assert artifact_store.verify_search_index() is False
    with conn:
        conn.execute(
            "INSERT INTO canonical_transcript_segments_fts(rowid, text) VALUES (?, ?)",
            (987654, "orphaned words"),
        )

    assert artifact_store.verify_search_index() is True

    assert conn.execute("SELECT COUNT(*) FROM canonical_transcript_segments_fts_docsize").fetchone()[0] == 0
    assert artifact_store.verify_search_index() is False
