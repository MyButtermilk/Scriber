from __future__ import annotations

import hashlib
import io
import json
import math
import sqlite3
import struct
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, current_thread

import pytest

from src import database
from src.data import meeting_store_audio
from src.data.meeting_store import (
    MAX_MEETING_NOTE_BODY_UTF8_BYTES,
    InvalidMeetingTransition,
    MeetingConflict,
    MeetingCreate,
    MeetingNotFound,
    MeetingStore,
    VoiceLibraryDisabled,
)
from src.meeting_analysis import stable_analysis_item_id
from src.speaker_enrollment import voice_reference_wav


def create_request(**overrides):
    values = {"title": "Product sync", "consent_confirmed": True}
    values.update(overrides)
    return MeetingCreate(**values)


def claim_delivery(store, meeting_id, *, target, request_payload):
    token = store.create_delivery_confirmation(meeting_id, fingerprint="a" * 64)
    delivery, claimed = store.claim_delivery_confirmation(
        meeting_id,
        confirmation_token=token,
        fingerprint="a" * 64,
        kind="webhook",
        target=target,
        request_payload=request_payload,
    )
    assert claimed
    return delivery


def test_partial_results_of_processing_change_the_date_that_the_open_page_polls(store):
    meeting_id = store.create(create_request())["id"]
    store.transition(meeting_id, "recording")
    chunk = store.add_audio_chunk(
        meeting_id,
        source="system",
        sequence=0,
        relative_path=f"{meeting_id}/chunks/system-0.wav",
        started_at_ms=0,
        ended_at_ms=2_000,
        sha256="a" * 64,
    )
    store.transition(meeting_id, "stopping")
    store.transition(meeting_id, "finalizing")

    def reports(write):
        before = store.active()["updatedAt"]
        write()
        return store.active()["updatedAt"] != before

    final = {"source": "system", "speakerLabel": "A", "startMs": 0, "endMs": 2_000, "text": "Final", "sequence": 0}
    assert reports(lambda: store.replace_segments(meeting_id, "canonical", [final]))
    segment = store.detail(meeting_id)["segments"][0]
    assert reports(
        lambda: store.register_speaker_embedding(meeting_id, segment["speakerId"], segment["id"], [1.0] + [0.0] * 255)
    )
    assert reports(
        lambda: store.add_audio_asset(
            meeting_id,
            kind="playback_mix",
            relative_path=f"{meeting_id}/final/playback.opus",
            codec="opus",
            sample_rate=48_000,
            channels=1,
            duration_ms=2_000,
            byte_size=1,
            sha256="b" * 64,
            track_manifest=[
                {
                    "source": "system",
                    "streamIndex": 0,
                    "codec": "opus",
                    "sampleRate": 48_000,
                    "channels": 1,
                    "timelineOriginMs": 0,
                    "durationMs": 2_000,
                    "sampleCount": 32_000,
                    "pcmSha256": "c" * 64,
                    "equalityVerified": False,
                }
            ],
        )
    )
    assert reports(lambda: store.quarantine_audio_chunk(meeting_id, chunk["id"], reason="corrupt"))
    # The summary already carries the percentage.
    assert not reports(
        lambda: store.set_processing_progress(meeting_id, phase="finalize", progress=0.5, status="Working")
    )

    ready = store.transition(meeting_id, "ready")
    store.replace_segments(meeting_id, "canonical", [])
    assert store.get(meeting_id)["updatedAt"] == ready["updatedAt"]


@pytest.mark.parametrize("paused", [False, True])
def test_capture_end_survives_processing_retries_recovery_and_reprocessing(store, monkeypatch, paused):
    now = "2026-09-25T07:04:46Z"
    monkeypatch.setattr("src.data.meeting_store._utc_now", lambda: now)
    monkeypatch.setattr("src.data.meeting_store_schema._utc_now", lambda: now)
    meeting_id = store.create(create_request())["id"]
    store.transition(meeting_id, "recording")
    if paused:
        store.transition(meeting_id, "paused")
    now = "2026-09-25T11:23:38Z"
    stopped = store.transition(meeting_id, "stopping")
    assert stopped["endedAt"] == now

    now = "2026-09-27T18:58:09Z"
    for state in ("stopping", "finalizing"):
        assert store.transition(meeting_id, state)["endedAt"] == stopped["endedAt"]
    assert store.recover_interrupted() == 1
    assert store.get(meeting_id)["endedAt"] == stopped["endedAt"]
    for state in (
        "finalizing",
        "finalization_failed",
        "finalizing",
        "analyzing",
        "analysis_failed",
        "analyzing",
        "ready",
    ):
        result = store.transition(meeting_id, state)
        assert result["endedAt"] == stopped["endedAt"]
        assert result["updatedAt"] == now
    reprocessing = store.reserve_full_reprocess(
        meeting_id, final_provider="soniox_async", analysis_model="test-model", voice_library_enabled=False
    )
    assert reprocessing["endedAt"] == stopped["endedAt"]
    for state in ("ready", "analyzing", "ready", "discarded"):
        assert store.transition(meeting_id, state)["endedAt"] == stopped["endedAt"]


def test_resumed_capture_reopens_end_but_keeps_original_start(store, monkeypatch):
    now = "2026-09-25T07:00:00Z"
    monkeypatch.setattr("src.data.meeting_store._utc_now", lambda: now)
    monkeypatch.setattr("src.data.meeting_store_schema._utc_now", lambda: now)
    meeting_id = store.create(create_request())["id"]
    original = store.transition(meeting_id, "recording")
    now = "2026-09-25T08:00:00Z"
    assert store.recover_interrupted() == 1
    assert store.get(meeting_id)["endedAt"] == now

    now = "2026-09-25T09:00:00Z"
    resumed = store.transition(meeting_id, "recording")
    assert resumed["startedAt"] == original["startedAt"]
    assert resumed["endedAt"] is None
    now = "2026-09-25T11:00:00Z"
    stopped = store.transition(meeting_id, "stopping")
    assert stopped["endedAt"] == now
    now = "2026-09-27T19:00:00Z"
    assert store.transition(meeting_id, "finalizing")["endedAt"] == stopped["endedAt"]


@pytest.mark.parametrize("state", ["stopping", "capture_failed"])
def test_capture_end_uses_native_stop_time_before_delayed_cleanup(store, monkeypatch, state):
    now = "2026-09-25T07:00:00Z"
    monkeypatch.setattr("src.data.meeting_store._utc_now", lambda: now)
    meeting_id = store.create(create_request())["id"]
    store.transition(meeting_id, "recording")
    native_end = datetime(2026, 9, 25, 11, 23, 38, tzinfo=UTC)
    now = "2026-09-27T18:58:09Z"
    stopped = store.transition(meeting_id, state, capture_ended_at=native_end)
    assert stopped["endedAt"] == "2026-09-25T11:23:38Z"
    assert store.transition(meeting_id, "finalizing")["endedAt"] == stopped["endedAt"]


def test_origin_is_first_class_without_fabricating_consent(store: MeetingStore):
    captured = store.create(MeetingCreate(title="Private call"))
    assert captured["origin"] == "captured"
    assert captured["consentConfirmed"] is False
    store.transition(captured["id"], "discarded")
    imported = store.create(MeetingCreate(title="Imported call", origin="imported"))
    assert imported["origin"] == "imported"
    with pytest.raises(ValueError, match="origin"):
        store.create(MeetingCreate(title="Invalid", origin="unknown"))


def test_transcription_mode_is_first_class_and_validated(store: MeetingStore):
    meeting = store.create(MeetingCreate(title="Quiet capture", transcription_mode="final_only"))
    assert meeting["transcriptionMode"] == "final_only"
    assert store.get(meeting["id"])["transcriptionMode"] == "final_only"

    store.transition(meeting["id"], "discarded")
    with pytest.raises(ValueError, match="transcription mode"):
        store.create(MeetingCreate(title="Invalid mode", transcription_mode="minute_chunks"))


@pytest.mark.parametrize(
    ("stored_model", "expected_model"),
    [
        ("muse-spark-1.2", "muse-spark-1.3"),
        ("muse-spark-1.2-contributor", "muse-spark-1.3"),
        ("Muse-Spark-1.2", "muse-spark-1.3"),
        ("muse-spark-1.3-contributor", "muse-spark-1.3"),
        ("  Muse-Spark-1.3-Contributor ", "muse-spark-1.3"),
        ("custom/muse-spark-1.2", "custom/muse-spark-1.2"),
        ("", ""),
    ],
)
def test_initialize_migrates_retired_meeting_model_without_rewriting_analysis_history(
    store: MeetingStore,
    stored_model: str,
    expected_model: str,
):
    meeting = store.create(create_request(analysis_model=stored_model))
    for title in ("First analysis", "Revised analysis"):
        store.save_output(
            meeting["id"],
            kind="analysis",
            payload={"title": title, "model": stored_model},
            provider=stored_model,
        )
    store.put_analysis_chunk(
        meeting["id"],
        stage="single",
        input_sha256="a" * 64,
        model=stored_model,
        schema_version="1",
        payload={"summary": "Existing provider result"},
    )
    before = store.detail(meeting["id"])
    database._close_all_connections()

    restarted = MeetingStore()
    restarted.initialize()
    restarted.initialize()
    database._close_all_connections()

    # Read from another connection to prove the migration was durably committed.
    after = MeetingStore().detail(meeting["id"])
    assert after["analysisModel"] == expected_model
    assert {key: value for key, value in after.items() if key != "analysisModel"} == {
        key: value for key, value in before.items() if key != "analysisModel"
    }
    assert MeetingStore().get_analysis_chunk(
        meeting["id"],
        stage="single",
        input_sha256="a" * 64,
        model=stored_model,
        schema_version="1",
    ) == {"summary": "Existing provider result"}


def test_completed_meeting_title_can_be_renamed_without_changing_its_state(store: MeetingStore):
    meeting = store.create(MeetingCreate(title="Original title"))
    database.save_transcript(
        {
            "id": meeting["id"],
            "title": "Original title",
            "status": "completed",
            "type": "meeting",
            "content": "Canonical meeting text",
        }
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")

    renamed = store.rename(meeting["id"], "  Customer follow-up  ")

    assert renamed["title"] == "Customer follow-up"
    assert renamed["state"] == "ready"
    assert store.detail(meeting["id"])["title"] == "Customer follow-up"
    assert database.get_transcript(meeting["id"])["title"] == "Customer follow-up"
    assert database.search_transcript_metadata("Customer follow-up")["total"] == 1
    assert database.search_transcript_metadata("Original title")["total"] == 0
    with pytest.raises(ValueError, match="title"):
        store.rename(meeting["id"], "   ")


def test_processing_progress_is_durable_monotonic_and_scoped_to_one_run(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    assert meeting["processingProgress"] is None
    finalizing = store.transition(meeting["id"], "finalizing")
    meeting_updated_at = finalizing["updatedAt"]

    checkpoint = store.set_processing_progress(
        meeting["id"],
        phase="finalize",
        progress=0.42,
        status="Creating canonical transcript",
    )

    assert checkpoint is not None
    assert checkpoint["phase"] == "finalize"
    assert checkpoint["progress"] == pytest.approx(0.42)
    assert checkpoint["status"] == "Creating canonical transcript"
    assert checkpoint["updatedAt"]
    assert store.get(meeting["id"])["processingProgress"] == checkpoint
    assert store.list()["items"][0]["processingProgress"] == checkpoint
    assert store.active()["processingProgress"] == checkpoint
    assert store.detail(meeting["id"])["processingProgress"] == checkpoint
    assert store.get(meeting["id"])["updatedAt"] == meeting_updated_at

    # A delayed callback within the same phase cannot move the durable UI
    # backwards.  The returned value is the checkpoint that remains canonical.
    regressed = store.set_processing_progress(
        meeting["id"],
        phase="finalize",
        progress=0.2,
        status="Older callback",
    )
    assert regressed == checkpoint

    # Finalization and its automatic analysis are one continuous progress run.
    store.transition(meeting["id"], "analyzing")
    assert store.get(meeting["id"])["processingProgress"] == checkpoint
    analysis = store.set_processing_progress(
        meeting["id"],
        phase="analysis",
        progress=0.83,
        status="Generating cited decisions",
    )
    assert analysis is not None
    assert analysis["progress"] == pytest.approx(0.83)

    # Terminal states and a later retry start with no claimed percentage until
    # that new run reports a real callback.
    store.transition(meeting["id"], "analysis_failed")
    assert store.get(meeting["id"])["processingProgress"] is None
    store.transition(meeting["id"], "analyzing")
    assert store.get(meeting["id"])["processingProgress"] is None
    with pytest.raises(ValueError, match="finite number"):
        store.set_processing_progress(meeting["id"], phase="analysis", progress=float("nan"), status="Invalid")
    store.transition(meeting["id"], "ready")
    assert store.set_processing_progress(meeting["id"], phase="analysis", progress=1.0, status="Late callback") is None
    assert store.get(meeting["id"])["processingProgress"] is None


def test_unlabeled_canonical_system_audio_has_stable_renameable_speaker(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    created = store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "unlabeled-system-audio",
                "source": "system",
                "startMs": 0,
                "endMs": 6_000,
                "text": "This is the remote side of the meeting.",
            },
            {
                "id": "unlabeled-system-audio-follow-up",
                "source": "system",
                "startMs": 6_000,
                "endMs": 12_000,
                "text": "The same generic source continues.",
            },
        ],
    )
    expected_speaker_id = hashlib.sha256(f"{meeting['id']}\0canonical\0system\0meeting audio".encode()).hexdigest()[:32]

    assert {item["speakerId"] for item in created} == {expected_speaker_id}
    assert {item["speakerLabel"] for item in created} == {"Meeting audio"}
    detail = store.detail(meeting["id"])
    assert detail["speakers"][0]["id"] == expected_speaker_id
    assert detail["speakers"][0]["displayName"] == "Meeting audio"
    assert {item["speakerId"] for item in detail["segments"]} == {expected_speaker_id}

    assignment = store.assign_speaker_display_name(meeting["id"], expected_speaker_id, "Ada Example")
    assert assignment["customDisplayName"] == "Ada Example"
    renamed = store.detail(meeting["id"])
    assert renamed["speakers"][0]["displayName"] == "Ada Example"
    assert {item["speakerLabel"] for item in renamed["segments"]} == {"Ada Example"}


def test_initialize_backfills_legacy_unlabeled_canonical_system_audio(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    with database._get_connection() as conn:
        conn.execute(
            """INSERT INTO meeting_segments
               (id,meeting_id,revision,source,provider_segment_id,speaker_id,
                speaker_label,start_ms,end_ms,text,confidence,alignment_quality,
                is_final,sequence,created_at)
               VALUES (?,?,'canonical','system','',NULL,'',0,6000,?,NULL,
                       'estimated',1,0,?)""",
            (
                "legacy-unlabeled-system-audio",
                meeting["id"],
                "Legacy remote speech.",
                "2026-01-01T00:00:00Z",
            ),
        )
        conn.commit()

    store.initialize()
    expected_speaker_id = hashlib.sha256(f"{meeting['id']}\0canonical\0system\0meeting audio".encode()).hexdigest()[:32]
    detail = store.detail(meeting["id"])
    assert detail["segments"][0]["speakerId"] == expected_speaker_id
    assert detail["segments"][0]["speakerLabel"] == "Meeting audio"
    assert [(item["id"], item["displayName"]) for item in detail["speakers"]] == [
        (expected_speaker_id, "Meeting audio")
    ]

    # Re-running initialization is idempotent and never undoes a local rename.
    store.assign_speaker_display_name(meeting["id"], expected_speaker_id, "Project room")
    store.initialize()
    migrated_again = store.detail(meeting["id"])
    assert len(migrated_again["speakers"]) == 1
    assert migrated_again["speakers"][0]["displayName"] == "Project room"
    assert migrated_again["segments"][0]["speakerLabel"] == "Project room"


def test_full_reprocess_reservation_is_atomic_and_preserves_canonical_rows(
    store: MeetingStore,
):
    meeting = store.create(create_request(final_provider="soniox_async"))
    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "canonical-before-reprocess",
                "source": "system",
                "startMs": 100,
                "endMs": 900,
                "text": "Existing canonical result",
                "speakerLabel": "Remote",
            }
        ],
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")

    reserved = store.reserve_full_reprocess(
        meeting["id"],
        final_provider="deepgram",
        analysis_model="gpt-5-mini",
        voice_library_enabled=True,
    )

    assert reserved["state"] == "finalizing"
    assert reserved["finalProvider"] == "deepgram"
    assert reserved["analysisModel"] == "gpt-5-mini"
    assert reserved["voiceLibraryEnabled"] is True
    assert reserved["captureMetadata"]["reprocessKind"] == "full_transcript"
    assert reserved["captureMetadata"]["reprocessPreviousProvider"] == "soniox_async"
    assert store.detail(meeting["id"])["segments"][0]["text"] == ("Existing canonical result")
    with pytest.raises(MeetingConflict, match="completed Meeting"):
        store.reserve_full_reprocess(
            meeting["id"],
            final_provider="soniox_async",
            analysis_model="",
            voice_library_enabled=False,
        )


def test_full_reprocess_can_restart_after_analysis_failure(store: MeetingStore):
    meeting = store.create(create_request(final_provider="soniox_async"))
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "analyzing")
    store.transition(
        meeting["id"],
        "analysis_failed",
        error_code="meeting_analysis_failed",
        error_message="Summary provider unavailable",
    )

    reserved = store.reserve_full_reprocess(
        meeting["id"],
        final_provider="deepgram",
        final_model="nova-3",
        analysis_model="gpt-5-mini",
        voice_library_enabled=False,
    )

    assert reserved["state"] == "finalizing"
    assert reserved["errorCode"] == ""
    assert reserved["errorMessage"] == ""
    assert reserved["captureMetadata"]["reprocessPreviousState"] == "analysis_failed"
    assert reserved["captureMetadata"]["reprocessFinalModel"] == "nova-3"


def test_changed_full_reprocess_transcript_marks_existing_outputs_stale_once(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    initial = [
        {
            "id": "canonical-initial",
            "source": "system",
            "speakerLabel": "Speaker 1",
            "startMs": 0,
            "endMs": 1_000,
            "text": "Original transcript",
            "alignmentQuality": "exact_word",
            "sequence": 0,
        }
    ]
    store.replace_segments(meeting["id"], "canonical", initial)
    store.save_output(
        meeting["id"],
        kind="analysis",
        payload={"executiveSummary": "Original summary", "actionItems": []},
    )

    replacement = [
        {
            **initial[0],
            "id": "canonical-reprocessed",
            "text": "Improved transcript",
        }
    ]
    store.replace_segments(
        meeting["id"],
        "canonical",
        replacement,
        advance_transcript_version_on_change=True,
    )
    first = store.detail(meeting["id"])

    assert first["transcriptEditVersion"] == 1
    assert first["outputs"][0]["transcriptEditVersion"] == 0

    # Retrying the same already-committed canonical result must not make the
    # stale boundary advance repeatedly.
    store.replace_segments(
        meeting["id"],
        "canonical",
        replacement,
        advance_transcript_version_on_change=True,
    )
    assert store.get(meeting["id"])["transcriptEditVersion"] == 1


def test_canonical_detail_hides_speakers_left_only_in_previous_or_live_revision(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "live-old",
                "revision": "live",
                "source": "system",
                "speakerLabel": "Old live speaker",
                "startMs": 0,
                "endMs": 1_000,
                "text": "Preview",
            }
        ],
    )
    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "canonical-old",
                "source": "system",
                "speakerLabel": "Old canonical speaker",
                "startMs": 0,
                "endMs": 1_000,
                "text": "Old result",
            }
        ],
    )
    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "canonical-new",
                "source": "system",
                "speakerLabel": "New canonical speaker",
                "startMs": 0,
                "endMs": 1_000,
                "text": "New result",
            }
        ],
    )

    detail = store.detail(meeting["id"])

    assert [speaker["displayName"] for speaker in detail["speakers"]] == ["New canonical speaker"]


def test_changed_full_reprocess_requires_speaker_participant_reconfirmation(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    first = store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "canonical-before",
                "source": "system",
                "speakerLabel": "Speaker 1",
                "startMs": 0,
                "endMs": 1_000,
                "text": "Before",
            }
        ],
    )[0]
    store.assign_speaker_participant(
        meeting["id"],
        first["speakerId"],
        {"name": "Ada Example", "address": "ada@example.com"},
    )

    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "canonical-after",
                "source": "system",
                "speakerLabel": "Speaker 1",
                "startMs": 0,
                "endMs": 1_200,
                "text": "After",
            }
        ],
        advance_transcript_version_on_change=True,
        reset_speaker_identity_on_change=True,
    )
    speaker = store.detail(meeting["id"])["speakers"][0]

    assert speaker["displayName"] == "Speaker 1"
    assert speaker["confirmedAttendee"] is None


def test_existing_meetings_migrate_to_live_and_final_mode(monkeypatch, tmp_path):
    database._close_all_connections()
    target = tmp_path / "legacy-transcription-mode.db"
    monkeypatch.setattr(database, "_DB_PATH", target)
    with sqlite3.connect(target) as conn:
        conn.executescript(
            """
            CREATE TABLE meetings (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                state TEXT NOT NULL,
                language TEXT NOT NULL DEFAULT 'auto',
                live_provider TEXT NOT NULL,
                final_provider TEXT NOT NULL,
                analysis_model TEXT NOT NULL DEFAULT '',
                aec_enabled INTEGER NOT NULL DEFAULT 1,
                voice_library_enabled INTEGER NOT NULL DEFAULT 0,
                consent_confirmed INTEGER NOT NULL DEFAULT 0,
                origin TEXT NOT NULL DEFAULT 'captured',
                started_at TEXT,
                ended_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error_code TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                capture_metadata_json TEXT NOT NULL DEFAULT '{}',
                audio_retention_days INTEGER NOT NULL DEFAULT 0,
                smart_turn_enabled INTEGER NOT NULL DEFAULT 1,
                auto_analyze INTEGER NOT NULL DEFAULT 1,
                transcript_edit_version INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO meetings (
                id,title,state,language,live_provider,final_provider,created_at,updated_at
            ) VALUES (
                '11111111111111111111111111111111','Legacy meeting','ready','auto',
                'soniox','soniox_async','2026-01-01T00:00:00+00:00','2026-01-01T01:00:00+00:00'
            );
            """
        )

    legacy_store = MeetingStore()
    legacy_store.initialize()

    assert legacy_store.get("1" * 32)["transcriptionMode"] == "live_final"
    with database._get_connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(meetings)")}
    assert "transcription_mode" in columns
    assert {
        "processing_phase",
        "processing_progress",
        "processing_status",
        "processing_progress_updated_at",
    }.issubset(columns)
    database._close_all_connections()


def test_meeting_segment_fts_migration_restores_rowid_parity_and_scoped_search(
    store: MeetingStore,
):
    meeting_id = store.create(create_request())["id"]
    segment = store.add_segments(
        meeting_id,
        [
            {
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 10,
                "endMs": 1010,
                "text": "migration needle",
            }
        ],
    )[0]
    conn = database._get_connection()
    conn.executescript(
        """
        DROP TRIGGER meeting_segments_fts_insert;
        DROP TRIGGER meeting_segments_fts_update;
        DROP TRIGGER meeting_segments_fts_delete;
        DROP TABLE meeting_segments_fts;
        CREATE VIRTUAL TABLE meeting_segments_fts USING fts5(
            meeting_id UNINDEXED, segment_id UNINDEXED, revision UNINDEXED,
            text, speaker_label, tokenize='unicode61'
        );
        INSERT INTO meeting_segments_fts(
            rowid,meeting_id,segment_id,revision,text,speaker_label
        ) SELECT rowid+100,meeting_id,id,revision,text,speaker_label FROM meeting_segments;
        """
    )
    conn.execute("UPDATE meeting_store_metadata SET value='1' WHERE key='meeting_segments_fts_schema_version'")
    conn.commit()

    MeetingStore().initialize()

    base_rowid = conn.execute("SELECT rowid FROM meeting_segments WHERE id=?", (segment["id"],)).fetchone()[0]
    fts_rowid = conn.execute("SELECT rowid FROM meeting_segments_fts WHERE segment_id=?", (segment["id"],)).fetchone()[
        0
    ]
    schema_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='meeting_segments_fts'").fetchone()[0]
    trigger_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='meeting_segments_fts_delete'").fetchone()[0]
    plan = conn.execute(
        """EXPLAIN QUERY PLAN SELECT 1 FROM meeting_segments s
           LEFT JOIN meeting_segments_fts f ON f.rowid=s.rowid
           WHERE f.rowid IS NULL LIMIT 1"""
    ).fetchall()

    assert fts_rowid == base_rowid
    assert "meeting_id, segment_id UNINDEXED, revision" in schema_sql
    assert "rowid=old.rowid" in trigger_sql.lower().replace(" ", "")
    assert any("VIRTUAL TABLE INDEX 0:=" in row[3] for row in plan)
    assert [item["id"] for item in store.search_segments(meeting_id, "needle")] == [segment["id"]]

    conn.execute("UPDATE meeting_segments SET text='updated token' WHERE id=?", (segment["id"],))
    conn.commit()
    assert store.search_segments(meeting_id, "needle") == []
    assert [item["id"] for item in store.search_segments(meeting_id, "updated")] == [segment["id"]]
    conn.execute("DELETE FROM meeting_segments WHERE id=?", (segment["id"],))
    conn.commit()
    assert conn.execute("SELECT 1 FROM meeting_segments_fts WHERE rowid=?", (base_rowid,)).fetchone() is None


def _insert_raw_outputs(conn, meeting_id: str, count: int, *, prefix: str = "raw") -> None:
    conn.executemany(
        """INSERT INTO meeting_outputs
           (id,meeting_id,kind,schema_version,status,payload_json,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        [
            (
                f"{prefix}-{index:06d}",
                meeting_id,
                "analysis",
                f"{prefix}-{index}",
                "completed",
                json.dumps({"summary": f"output token{index} {prefix}needle"}),
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
            )
            for index in range(count)
        ],
    )


def _output_fts_parity(conn) -> tuple[int, int, int]:
    base = conn.execute("SELECT COUNT(*) FROM meeting_outputs").fetchone()[0]
    fts = conn.execute("SELECT COUNT(*) FROM meeting_outputs_fts").fetchone()[0]
    aligned = conn.execute(
        """SELECT COUNT(*) FROM meeting_outputs o
           JOIN meeting_outputs_fts f ON f.rowid=o.rowid
           WHERE f.output_id=o.id AND f.meeting_id=o.meeting_id AND f.kind=o.kind
             AND f.payload=o.payload_json"""
    ).fetchone()[0]
    return base, fts, aligned


def _install_legacy_output_fts(conn) -> None:
    """Recreate the version-0 index keyed by output_id with arbitrary rowids."""
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS meeting_outputs_fts_insert;
        DROP TRIGGER IF EXISTS meeting_outputs_fts_update;
        DROP TRIGGER IF EXISTS meeting_outputs_fts_delete;
        DROP TABLE IF EXISTS meeting_outputs_fts;
        CREATE VIRTUAL TABLE meeting_outputs_fts USING fts5(
            meeting_id UNINDEXED, output_id UNINDEXED, kind UNINDEXED,
            payload, tokenize='unicode61'
        );
        CREATE TRIGGER meeting_outputs_fts_insert AFTER INSERT ON meeting_outputs BEGIN
            INSERT INTO meeting_outputs_fts(meeting_id,output_id,kind,payload)
            VALUES (new.meeting_id,new.id,new.kind,new.payload_json);
        END;
        CREATE TRIGGER meeting_outputs_fts_update AFTER UPDATE ON meeting_outputs BEGIN
            DELETE FROM meeting_outputs_fts WHERE output_id=old.id;
            INSERT INTO meeting_outputs_fts(meeting_id,output_id,kind,payload)
            VALUES (new.meeting_id,new.id,new.kind,new.payload_json);
        END;
        CREATE TRIGGER meeting_outputs_fts_delete AFTER DELETE ON meeting_outputs BEGIN
            DELETE FROM meeting_outputs_fts WHERE output_id=old.id;
        END;
        DELETE FROM meeting_store_metadata WHERE key='meeting_outputs_fts_schema_version';
        """
    )


def test_meeting_output_fts_migrates_legacy_index_to_rowid_parity(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    saved = store.save_output(meeting_id, kind="analysis", payload={"summary": "legacy needle"})
    conn = database._get_connection()
    _install_legacy_output_fts(conn)
    _insert_raw_outputs(conn, meeting_id, 25)
    # Legacy rowids do not match base rowids, and one row was never indexed.
    conn.execute("UPDATE meeting_outputs_fts SET rowid=rowid+1000")
    conn.execute("DELETE FROM meeting_outputs_fts WHERE output_id='raw-000003'")
    conn.commit()

    MeetingStore().initialize()

    assert _output_fts_parity(conn) == (26, 26, 26)
    version = conn.execute(
        "SELECT value FROM meeting_store_metadata WHERE key='meeting_outputs_fts_schema_version'"
    ).fetchone()[0]
    assert version == "1"
    trigger_sql = {
        row[0]: row[1].lower().replace(" ", "").replace("\n", "")
        for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE name LIKE 'meeting_outputs_fts_%'")
    }
    assert "rowid=old.rowid" in trigger_sql["meeting_outputs_fts_delete"]
    assert "afterupdateofpayload_json,kind,meeting_idonmeeting_outputs" in trigger_sql["meeting_outputs_fts_update"]
    hits = conn.execute("SELECT output_id FROM meeting_outputs_fts WHERE meeting_outputs_fts MATCH 'legacy'").fetchall()
    assert [row[0] for row in hits] == [saved["id"]]

    # A second initialization is a no-op that keeps the same parity and rowids.
    before = conn.execute("SELECT rowid, output_id FROM meeting_outputs_fts ORDER BY rowid").fetchall()
    MeetingStore().initialize()
    assert _output_fts_parity(conn) == (26, 26, 26)
    assert conn.execute("SELECT rowid, output_id FROM meeting_outputs_fts ORDER BY rowid").fetchall() == before


def test_meeting_output_fts_triggers_track_insert_update_delete_and_cascade(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    first = store.save_output(meeting_id, kind="analysis", payload={"summary": "alpha"})
    conn = database._get_connection()
    assert _output_fts_parity(conn) == (1, 1, 1)

    def matches(term: str) -> list[str]:
        return [
            row[0]
            for row in conn.execute(
                "SELECT output_id FROM meeting_outputs_fts WHERE meeting_outputs_fts MATCH ?", (term,)
            ).fetchall()
        ]

    assert matches("alpha") == [first["id"]]
    # Regenerating the same kind updates the row in place through the trigger.
    second = store.save_output(meeting_id, kind="analysis", payload={"summary": "bravo"})
    assert second["id"] == first["id"]
    assert matches("alpha") == [] and matches("bravo") == [first["id"]]
    assert _output_fts_parity(conn) == (1, 1, 1)

    # Status-only updates do not touch the index; payload updates do.
    fts_rowid = conn.execute("SELECT rowid FROM meeting_outputs_fts").fetchone()[0]
    conn.execute("UPDATE meeting_outputs SET status='failed' WHERE id=?", (first["id"],))
    conn.execute(
        "UPDATE meeting_outputs SET payload_json=? WHERE id=?", (json.dumps({"summary": "charlie"}), first["id"])
    )
    conn.commit()
    assert matches("charlie") == [first["id"]]
    assert conn.execute("SELECT rowid FROM meeting_outputs_fts").fetchone()[0] == fts_rowid

    _insert_raw_outputs(conn, meeting_id, 3)
    conn.commit()
    assert _output_fts_parity(conn) == (4, 4, 4)
    conn.execute("DELETE FROM meeting_outputs WHERE id='raw-000001'")
    conn.commit()
    assert _output_fts_parity(conn) == (3, 3, 3)
    assert "raw-000001" not in matches("rawneedle")

    store.transition(meeting_id, "recording")
    store.transition(meeting_id, "stopping")
    store.transition(meeting_id, "finalizing")
    store.transition(meeting_id, "ready")
    assert store.delete(meeting_id)
    assert _output_fts_parity(conn) == (0, 0, 0)


def test_meeting_output_fts_repairs_drift_incrementally(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    conn = database._get_connection()
    _insert_raw_outputs(conn, meeting_id, 10)
    conn.commit()
    keep = conn.execute("SELECT rowid FROM meeting_outputs_fts WHERE output_id='raw-000005'").fetchone()[0]
    # Simulate drift: a missing index row, an orphan and a misattributed row.
    conn.execute("DROP TRIGGER meeting_outputs_fts_delete")
    conn.execute("DELETE FROM meeting_outputs WHERE id='raw-000002'")
    conn.execute("DELETE FROM meeting_outputs_fts WHERE output_id='raw-000007'")
    conn.execute("UPDATE meeting_outputs_fts SET output_id='wrong' WHERE output_id='raw-000008'")
    conn.commit()

    MeetingStore().initialize()

    assert _output_fts_parity(conn) == (9, 9, 9)
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='meeting_outputs_fts_delete'").fetchone()
    # Healthy rows keep their index row; repair is not a full rebuild.
    assert conn.execute("SELECT output_id FROM meeting_outputs_fts WHERE rowid=?", (keep,)).fetchone()[0] == (
        "raw-000005"
    )


def test_meeting_output_fts_initialization_scales_linearly(store: MeetingStore):
    import time

    meeting_id = store.create(create_request())["id"]
    conn = database._get_connection()
    _install_legacy_output_fts(conn)
    _insert_raw_outputs(conn, meeting_id, 4000)
    conn.commit()

    started = time.perf_counter()
    MeetingStore().initialize()
    migrated = time.perf_counter() - started
    assert _output_fts_parity(conn) == (4000, 4000, 4000)

    # Simulate one missing row: repair must not scan the index once per output.
    conn.execute("DELETE FROM meeting_outputs_fts WHERE output_id='raw-002000'")
    conn.commit()
    started = time.perf_counter()
    MeetingStore().initialize()
    repaired = time.perf_counter() - started
    started = time.perf_counter()
    MeetingStore().initialize()
    steady = time.perf_counter() - started
    assert _output_fts_parity(conn) == (4000, 4000, 4000)
    plan = conn.execute(
        """EXPLAIN QUERY PLAN SELECT 1 FROM meeting_outputs o
           LEFT JOIN meeting_outputs_fts f ON f.rowid=o.rowid
           WHERE f.rowid IS NULL LIMIT 1"""
    ).fetchall()
    assert any("VIRTUAL TABLE INDEX 0:=" in row[3] for row in plan)
    # Generous wall-clock bound; the legacy NOT EXISTS scan grew quadratically.
    assert max(migrated, repaired, steady) < 5.0


def test_recording_state_check_does_not_decode_capture_history(store: MeetingStore, monkeypatch):
    meeting_id = store.create(create_request())["id"]
    store.transition(meeting_id, "recording", capture_metadata={"captureId": "active", "sessions": list(range(50))})

    def unexpected_decode(*_args):
        pytest.fail("the recording watchdog decoded a full meeting")

    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_meeting", unexpected_decode)
        assert store.state(meeting_id) == "recording"
        with pytest.raises(MeetingNotFound):
            store.state("missing")
    store.transition(meeting_id, "paused")
    assert store.state(meeting_id) == "paused"


def test_active_lookup_skips_finished_history_during_live_mic_admission(store: MeetingStore):
    meeting = store.create(create_request())
    with database._get_connection() as conn:
        conn.executemany(
            """INSERT INTO meetings (id, title, state, live_provider, final_provider, created_at, updated_at)
               VALUES (?, 'finished', 'ready', '', '', '2099-01-01', '2099-01-01')""",
            [(f"finished-{index}",) for index in range(500)],
        )

    def bounded_lookup():
        # Abort a history scan without depending on machine speed.
        conn.set_progress_handler(lambda: 1, 1000)
        try:
            return store.active()
        finally:
            conn.set_progress_handler(None, 0)

    assert bounded_lookup()["id"] == meeting["id"]
    store.transition(meeting["id"], "capture_failed")
    assert bounded_lookup() is None


def test_enforces_one_open_meeting_and_state_transitions(store: MeetingStore):
    meeting = store.create(create_request())
    assert meeting["state"] == "starting"
    with pytest.raises(MeetingConflict, match="already open"):
        store.create(create_request(title="Second call"))

    recording = store.transition(meeting["id"], "recording", capture_metadata={"captureId": "safe-id"})
    assert recording["startedAt"]
    assert recording["captureMetadata"] == {"captureId": "safe-id"}
    assert store.transition(meeting["id"], "paused")["state"] == "paused"
    assert store.transition(meeting["id"], "recording")["state"] == "recording"
    with pytest.raises(InvalidMeetingTransition):
        store.transition(meeting["id"], "ready")

    store.transition(meeting["id"], "stopping")
    store.transition(meeting["id"], "finalizing")
    assert store.transition(meeting["id"], "ready")["state"] == "ready"
    assert store.create(create_request(title="Next call"))["state"] == "starting"


def test_detail_validates_meeting_inside_its_read_snapshot(store: MeetingStore, monkeypatch: pytest.MonkeyPatch):
    meeting = store.create(create_request())
    original_get = store.get
    get_calls = 0

    def counted_get(meeting_id: str):
        nonlocal get_calls
        get_calls += 1
        return original_get(meeting_id)

    monkeypatch.setattr(store, "get", counted_get)
    detail = store.detail(meeting["id"])

    assert detail["id"] == meeting["id"]
    assert detail["notes"] == []
    assert detail["actionItems"] == []
    assert detail["audioGaps"] == []
    assert detail["audioAssets"] == []
    assert detail["transcriptCheckpoints"] == []
    assert get_calls == 0


def test_detail_children_share_one_read_snapshot(store: MeetingStore, monkeypatch):
    meeting = store.create(create_request(title="old title"))
    meeting_id = meeting["id"]
    segment = store.add_segments(
        meeting_id,
        [
            {
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1000,
                "text": "old segment",
            }
        ],
    )[0]
    selected = Event()
    release = Event()
    original_get_connection = database._get_connection

    class PausingCursor:
        def __init__(self, cursor):
            self._cursor = cursor

        def fetchone(self):
            row = self._cursor.fetchone()
            selected.set()
            assert release.wait(timeout=15.0)
            return row

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    class PausingConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, sql, params=()):
            cursor = self._connection.execute(sql, params)
            if sql.strip().startswith("SELECT * FROM meetings WHERE id"):
                return PausingCursor(cursor)
            return cursor

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def get_connection():
        connection = original_get_connection()
        if current_thread().name.startswith("meeting-detail"):
            return PausingConnection(connection)
        return connection

    monkeypatch.setattr(database, "_get_connection", get_connection)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="meeting-detail") as executor:
        future = executor.submit(store.detail, meeting_id, revision="live")
        assert selected.wait(timeout=15.0)
        with sqlite3.connect(database._DB_PATH) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("UPDATE meetings SET title='new title' WHERE id=?", (meeting_id,))
            writer.execute("UPDATE meeting_segments SET text='new segment' WHERE id=?", (segment["id"],))
            writer.commit()
        release.set()
        detail = future.result(timeout=3)

    assert detail["title"] == "old title"
    assert detail["segments"][0]["text"] == "old segment"


def test_state_transition_compare_and_swap_blocks_retry_discard_race(
    store: MeetingStore,
):
    meeting_id = store.create(create_request())["id"]
    store.transition(meeting_id, "finalizing")
    store.transition(meeting_id, "finalization_failed")
    first = MeetingStore()
    second = MeetingStore()
    barrier = Barrier(2)

    def gate_first_read(instance: MeetingStore) -> None:
        original_get = instance.get
        first_read = True

        def gated_get(value: str):
            nonlocal first_read
            current = original_get(value)
            if first_read:
                first_read = False
                barrier.wait(timeout=2)
            return current

        instance.get = gated_get  # type: ignore[method-assign]

    gate_first_read(first)
    gate_first_read(second)

    def transition(instance: MeetingStore, state: str):
        try:
            return instance.transition(meeting_id, state)["state"]
        except MeetingConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        retry = executor.submit(transition, first, "finalizing")
        discard = executor.submit(transition, second, "discarded")
        outcomes = {retry.result(timeout=5), discard.result(timeout=5)}

    assert "conflict" in outcomes
    assert len(outcomes) == 2
    assert store.get(meeting_id)["state"] in {"finalizing", "discarded"}


@pytest.mark.parametrize(
    ("failed_state", "transitions"),
    [
        ("finalization_failed", ("finalizing", "finalization_failed")),
        ("capture_failed", ("capture_failed",)),
        ("interrupted", ("interrupted",)),
    ],
)
def test_final_provider_retry_change_is_normalized_recoverable_and_rollbackable(
    store: MeetingStore,
    failed_state: str,
    transitions: tuple[str, ...],
):
    meeting_id = store.create(create_request(final_provider="soniox_async"))["id"]
    for state in transitions:
        store.transition(meeting_id, state)

    previous = store.change_final_provider_for_retry(
        meeting_id,
        "  DEEPGRAM_ASYNC  ",
        expected_state=failed_state,
        expected_final_provider=" SONIOX_ASYNC ",
        allowed_providers={"soniox_async", "deepgram_async"},
    )
    assert previous == "soniox_async"
    assert store.get(meeting_id)["finalProvider"] == "deepgram_async"

    replaced = store.change_final_provider_for_retry(
        meeting_id,
        previous,
        expected_state=failed_state,
        expected_final_provider="deepgram_async",
        allowed_providers={"soniox_async", "deepgram_async"},
    )
    assert replaced == "deepgram_async"
    assert store.get(meeting_id)["finalProvider"] == "soniox_async"


def test_full_reprocess_provider_retry_switches_and_restores_frozen_model(
    store: MeetingStore,
):
    meeting = store.create(create_request(final_provider="soniox_async"))
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "analyzing")
    store.transition(meeting["id"], "ready")
    store.reserve_full_reprocess(
        meeting["id"],
        final_provider="soniox_async",
        final_model="stt-async-v4",
        analysis_model="gpt-5-mini",
        voice_library_enabled=True,
    )
    store.transition(meeting["id"], "finalization_failed")

    previous = store.change_final_provider_for_retry(
        meeting["id"],
        "deepgram_async",
        expected_state="finalization_failed",
        expected_final_provider="soniox_async",
        allowed_providers={"soniox_async", "deepgram_async"},
        final_model="nova-3",
    )
    switched = store.get(meeting["id"])
    assert previous == "soniox_async"
    assert switched["finalProvider"] == "deepgram_async"
    assert switched["captureMetadata"]["reprocessFinalModel"] == "nova-3"

    replaced = store.change_final_provider_for_retry(
        meeting["id"],
        previous,
        expected_state="finalization_failed",
        expected_final_provider="deepgram_async",
        allowed_providers={"soniox_async", "deepgram_async"},
        final_model="stt-async-v4",
    )
    restored = store.get(meeting["id"])
    assert replaced == "deepgram_async"
    assert restored["finalProvider"] == "soniox_async"
    assert restored["captureMetadata"]["reprocessFinalModel"] == "stt-async-v4"


def test_full_reprocess_provider_retry_rejects_switch_without_frozen_model(
    store: MeetingStore,
):
    meeting = store.create(create_request(final_provider="soniox_async"))
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    store.reserve_full_reprocess(
        meeting["id"],
        final_provider="soniox_async",
        final_model="stt-async-v4",
        analysis_model="gpt-5-mini",
        voice_library_enabled=True,
    )
    store.transition(meeting["id"], "finalization_failed")

    with pytest.raises(ValueError, match="requires its frozen model"):
        store.change_final_provider_for_retry(
            meeting["id"],
            "deepgram_async",
            expected_state="finalization_failed",
            expected_final_provider="soniox_async",
            allowed_providers={"soniox_async", "deepgram_async"},
        )

    unchanged = store.get(meeting["id"])
    assert unchanged["finalProvider"] == "soniox_async"
    assert unchanged["captureMetadata"]["reprocessFinalModel"] == "stt-async-v4"


def test_final_provider_retry_change_rejects_stale_provider_and_state(
    store: MeetingStore,
):
    meeting_id = store.create(create_request(final_provider="soniox_async"))["id"]
    store.transition(meeting_id, "capture_failed")
    store.change_final_provider_for_retry(
        meeting_id,
        "assemblyai",
        expected_state="capture_failed",
        expected_final_provider="soniox_async",
        allowed_providers={"soniox_async", "assemblyai", "deepgram_async"},
    )

    with pytest.raises(MeetingConflict, match="changed concurrently"):
        store.change_final_provider_for_retry(
            meeting_id,
            "deepgram_async",
            expected_state="capture_failed",
            expected_final_provider="soniox_async",
            allowed_providers={"soniox_async", "assemblyai", "deepgram_async"},
        )
    assert store.get(meeting_id)["finalProvider"] == "assemblyai"

    store.transition(meeting_id, "finalizing")
    with pytest.raises(MeetingConflict, match="state changed"):
        store.change_final_provider_for_retry(
            meeting_id,
            "deepgram_async",
            expected_state="capture_failed",
            expected_final_provider="assemblyai",
            allowed_providers={"assemblyai", "deepgram_async"},
        )
    assert store.get(meeting_id)["finalProvider"] == "assemblyai"


def test_final_provider_retry_change_enforces_caller_whitelist_without_mutation(
    store: MeetingStore,
):
    meeting_id = store.create(create_request(final_provider="soniox_async"))["id"]
    store.transition(meeting_id, "interrupted")

    with pytest.raises(ValueError, match="Unsupported final meeting"):
        store.change_final_provider_for_retry(
            meeting_id,
            "untrusted-provider",
            expected_state="interrupted",
            expected_final_provider="soniox_async",
            allowed_providers={"soniox_async", "deepgram_async"},
        )
    assert store.get(meeting_id)["finalProvider"] == "soniox_async"


def test_final_provider_retry_change_rejects_nonrecoverable_meeting_state(
    store: MeetingStore,
):
    meeting_id = store.create(create_request(final_provider="soniox_async"))["id"]

    with pytest.raises(MeetingConflict, match="recoverable failed Meeting state"):
        store.change_final_provider_for_retry(
            meeting_id,
            "deepgram_async",
            expected_state="starting",
            expected_final_provider="soniox_async",
            allowed_providers={"soniox_async", "deepgram_async"},
        )
    assert store.get(meeting_id)["finalProvider"] == "soniox_async"


def test_chat_history_reads_empty_and_populated_threads_together(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    threads = [store.create_chat_thread(meeting_id, str(i)) for i in range(10)]
    first = store.add_chat_message(threads[0]["id"], role="user", content="Question")
    second = store.add_chat_message(threads[0]["id"], role="assistant", content="Answer", citations=["one", "two"])
    queries = []
    conn = database._get_connection()
    conn.set_trace_callback(queries.append)
    try:
        result = store.chat_threads(meeting_id)
    finally:
        conn.set_trace_callback(None)
    by_id = {row["id"]: row["messages"] for row in result}
    assert len(result) == len(threads)
    assert by_id[threads[0]["id"]] == sorted([first, second], key=lambda m: (m["createdAt"], m["id"]))
    assert all(not by_id[row["id"]] for row in threads[1:])
    assert len([sql for sql in queries if "meeting_chat" in sql]) == 1


def test_segment_upsert_returns_the_id_retained_by_sqlite(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    turn = {"source": "system", "revision": "canonical", "sequence": 2, "text": "first"}
    original = store.add_segments(meeting_id, [turn])[0]
    corrected = store.add_segments(meeting_id, [{**turn, "text": "corrected"}])[0]
    stored = store.detail(meeting_id)["segments"]
    assert len(stored) == 1
    assert corrected["id"] == original["id"] == stored[0]["id"]
    assert stored[0]["text"] == "corrected"


def test_repeated_speaker_turns_only_insert_distinct_speakers(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    conn = database._get_connection()
    inserts = []

    def trace(sql):
        if sql.lstrip().startswith("INSERT INTO meeting_speakers"):
            inserts.append(sql)

    conn.set_trace_callback(trace)
    try:
        turns = store.replace_segments(
            meeting_id,
            "canonical",
            [
                {
                    "sequence": i,
                    "revision": "canonical",
                    "source": "system",
                    "speakerLabel": f"Speaker {i % 2}",
                    "text": str(i),
                }
                for i in range(500)
            ],
        )
    finally:
        conn.set_trace_callback(None)
    assert len(inserts) == 2
    assert len(turns) == 500
    assert len({turn["speakerId"] for turn in turns}) == 2
    assert len(store.detail(meeting_id)["speakers"]) == 2


def test_child_reads_check_existence_without_decoding_parent_metadata(store: MeetingStore, monkeypatch):
    meeting_id = store.create(create_request())["id"]

    def unexpected_decode(*args):
        pytest.fail("child-only reads should not deserialize the meeting")

    monkeypatch.setattr(store, "_meeting", unexpected_decode)
    for read in (
        store.notes,
        store.deliveries,
        store.audio_assets,
        store.audio_gaps,
        store.transcript_checkpoints,
    ):
        assert read(meeting_id) == []
        with pytest.raises(MeetingNotFound):
            read("absent")


def test_keeps_live_and_canonical_revisions_separate(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    store.add_segments(
        meeting_id,
        [
            {
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 100,
                "endMs": 900,
                "text": "rough words",
                "speakerLabel": "You",
            }
        ],
    )
    assert store.detail(meeting_id)["segments"][0]["text"] == "rough words"
    store.add_segments(
        meeting_id,
        [
            {
                "revision": "canonical",
                "source": "mixed",
                "sequence": 0,
                "startMs": 100,
                "endMs": 900,
                "text": "Corrected words.",
                "speakerLabel": "Alex",
            }
        ],
    )
    assert store.detail(meeting_id)["segments"][0]["text"] == "Corrected words."
    assert store.detail(meeting_id, revision="live")["segments"][0]["text"] == "rough words"
    assert store.detail(meeting_id, revision="live")["segments"][0]["alignmentQuality"] == "estimated"

    detail = store.detail(meeting_id)
    speaker = detail["speakers"][-1]
    assert speaker["displayName"] == "Alex"
    assert store.rename_speaker(meeting_id, speaker["id"], "Alexandra") == 1
    renamed = store.detail(meeting_id)
    assert renamed["segments"][0]["speakerLabel"] == "Alexandra"


def test_append_live_segment_allocates_source_sequences_atomically(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    barrier = Barrier(8)

    def append(index: int):
        barrier.wait(timeout=5)
        return store.append_live_segment(
            meeting_id,
            {
                "id": f"live-{index}",
                "source": "microphone",
                "startMs": index * 1_000,
                "endMs": index * 1_000 + 800,
                "text": f"Segment {index}",
                "speakerLabel": "You",
                "alignmentQuality": "provider_segment",
            },
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        rows = list(executor.map(append, range(8)))

    assert sorted(row["sequence"] for row in rows) == list(range(8))
    persisted = store.detail(meeting_id, revision="live")["segments"]
    assert len(persisted) == 8
    assert sorted(row["sequence"] for row in persisted) == list(range(8))


def test_append_live_segment_is_idempotent_by_segment_id(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    payload = {
        "id": "provider-final-1",
        "source": "system",
        "startMs": 200,
        "endMs": 900,
        "text": "Remote update",
        "speakerLabel": "Speaker 1",
    }
    first = store.append_live_segment(meeting_id, payload)
    repeated = store.append_live_segment(meeting_id, payload)

    assert repeated == first
    assert len(store.detail(meeting_id, revision="live")["segments"]) == 1


def test_transcript_corrections_are_versioned_searchable_and_mark_outputs_stale(
    store: MeetingStore,
):
    meeting_id = store.create(create_request())["id"]
    store.replace_segments(
        meeting_id,
        "canonical",
        [
            {
                "id": "canonical-editable",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Ship on Thorsday",
                "speakerLabel": "Speaker 1",
            }
        ],
    )
    store.transition(meeting_id, "finalizing")
    store.transition(meeting_id, "ready")
    store.save_output(meeting_id, kind="analysis", payload={"actionItems": []}, provider="test-model")

    edited = store.edit_segment(
        meeting_id,
        "canonical-editable",
        "Ship on Thursday",
        expected_edit_version=0,
    )

    assert edited["transcriptEditVersion"] == 1
    assert edited["outputsStale"] is True
    assert edited["segment"]["text"] == "Ship on Thursday"
    assert edited["segment"]["editVersion"] == 1
    assert store.search_segments(meeting_id, "Thursday")[0]["id"] == "canonical-editable"
    assert store.search_segments(meeting_id, "Thorsday") == []
    detail = store.detail(meeting_id)
    assert detail["transcriptEditVersion"] == 1
    assert detail["outputs"][0]["transcriptEditVersion"] == 0
    with pytest.raises(MeetingConflict, match="changed in another view"):
        store.edit_segment(
            meeting_id,
            "canonical-editable",
            "Ship next Thursday",
            expected_edit_version=0,
        )

    undone = store.undo_segment_edit(meeting_id, "canonical-editable", expected_edit_version=1)
    assert undone["transcriptEditVersion"] == 2
    assert undone["segment"]["text"] == "Ship on Thorsday"
    history = store.segment_edit_history(meeting_id, "canonical-editable")
    assert [item["operation"] for item in history] == ["undo", "edit"]


def test_replace_segments_atomically_removes_stale_canonical_tail_and_fts_rows(
    store: MeetingStore,
):
    meeting_id = store.create(create_request())["id"]
    store.replace_segments(
        meeting_id,
        "canonical",
        [
            {
                "id": "canonical-0",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Current first turn",
            },
            {
                "id": "canonical-1",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "startMs": 1_000,
                "endMs": 2_000,
                "text": "obsolete tail marker",
            },
        ],
    )

    replaced = store.replace_segments(
        meeting_id,
        "canonical",
        [
            {
                "id": "canonical-retry-0",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 800,
                "text": "Shorter retry result",
            }
        ],
    )

    assert [item["id"] for item in replaced] == ["canonical-retry-0"]
    assert [item["id"] for item in store.detail(meeting_id)["segments"]] == ["canonical-retry-0"]
    assert store.search_segments(meeting_id, "obsolete tail marker") == []


def _long_transcript(count: int) -> list[dict[str, object]]:
    texts = {3: "before\x00after", 700: "Launch 🚀 done"}
    return [
        {
            "id": f"turn-{i:05d}",
            "source": "microphone" if i % 3 == 0 else "system",
            "sequence": i,
            "startMs": i * 1_000,
            "endMs": i * 1_000 + 900,
            "text": texts.get(i, f"Turn number{i}"),
            "confidence": None if i % 2 else 0.5,
            "speakerLabel": f"Speaker {i % 4}",
        }
        for i in range(count)
    ]


def test_replace_segments_saves_a_long_transcript_in_few_statements(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    turns = _long_transcript(1_203)
    conn = database._get_connection()
    inserts = set()

    def trace(sql):
        if sql.lstrip().startswith("INSERT INTO meeting_segments ("):
            # The callback repeats the statement for every trigger it fires.
            inserts.add(sql)

    conn.set_trace_callback(trace)
    try:
        returned = store.replace_segments(meeting_id, "canonical", turns)
    finally:
        conn.set_trace_callback(None)

    # Every statement flushes the full-text index once.
    assert 1 <= len(inserts) <= 12
    expected = [
        (t["id"], t["source"], t["sequence"], t["startMs"], t["endMs"], t["text"], t["confidence"], t["speakerLabel"])
        for t in turns
    ]
    stored = conn.execute(
        """SELECT id,source,sequence,start_ms,end_ms,text,confidence,speaker_label
           FROM meeting_segments WHERE meeting_id=? ORDER BY rowid""",
        (meeting_id,),
    ).fetchall()
    assert [tuple(row) for row in stored] == expected
    assert [turn["id"] for turn in returned] == [turn["id"] for turn in turns]
    indexed = conn.execute(
        """SELECT s.id,f.meeting_id,f.segment_id,f.revision,f.text,f.speaker_label
           FROM meeting_segments_fts f JOIN meeting_segments s ON s.rowid=f.rowid ORDER BY f.rowid"""
    ).fetchall()
    assert [tuple(row) for row in indexed] == [
        (t["id"], meeting_id, t["id"], "canonical", t["text"], t["speakerLabel"]) for t in turns
    ]
    with conn:
        conn.execute("INSERT INTO meeting_segments_fts(meeting_segments_fts) VALUES('integrity-check')")
    assert "turn-01202" in {hit["id"] for hit in store.search_segments(meeting_id, "number1202")}


def test_replace_segments_keeps_the_old_transcript_when_a_late_row_fails(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    store.replace_segments(meeting_id, "canonical", _long_transcript(40))
    replacement = [{**turn, "id": f"new-{turn['id']}", "text": "Replacement"} for turn in _long_transcript(1_203)]
    replacement[-1]["id"] = replacement[0]["id"]

    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: meeting_segments.id"):
        store.replace_segments(meeting_id, "canonical", replacement)

    assert [item["id"] for item in store.detail(meeting_id)["segments"]] == [f"turn-{i:05d}" for i in range(40)]
    assert store.search_segments(meeting_id, "Replacement") == []
    assert "turn-00039" in {hit["id"] for hit in store.search_segments(meeting_id, "number39")}


def test_replace_segments_rolls_back_delete_when_replacement_is_invalid(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    store.replace_segments(
        meeting_id,
        "canonical",
        [
            {
                "id": "canonical-safe",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Keep me",
            }
        ],
    )

    with pytest.raises(ValueError, match="alignment quality"):
        store.replace_segments(
            meeting_id,
            "canonical",
            [
                {
                    "revision": "canonical",
                    "source": "system",
                    "sequence": 0,
                    "startMs": 0,
                    "endMs": 500,
                    "text": "Invalid",
                    "alignmentQuality": "unproven",
                }
            ],
        )

    assert [item["id"] for item in store.detail(meeting_id)["segments"]] == ["canonical-safe"]


def test_replace_segments_rejects_reversed_timestamps_before_mutating_snapshot(
    store: MeetingStore,
):
    meeting_id = store.create(create_request())["id"]
    store.replace_segments(
        meeting_id,
        "canonical",
        [
            {
                "id": "canonical-safe",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Keep me",
            }
        ],
    )

    with pytest.raises(ValueError, match="endMs must be greater than or equal to startMs"):
        store.replace_segments(
            meeting_id,
            "canonical",
            [
                {
                    "id": "would-replace",
                    "revision": "canonical",
                    "source": "system",
                    "sequence": 0,
                    "startMs": 0,
                    "endMs": 500,
                    "text": "New first turn",
                },
                {
                    "id": "reversed",
                    "revision": "canonical",
                    "source": "system",
                    "sequence": 1,
                    "startMs": 5_000,
                    "endMs": 1_000,
                    "text": "Invalid reversed turn",
                    "speakerLabel": "Should not persist",
                },
            ],
        )

    detail = store.detail(meeting_id)
    assert [item["id"] for item in detail["segments"]] == ["canonical-safe"]
    assert detail["segments"][0]["durationMs"] == 1_000
    assert all(item["label"] != "Should not persist" for item in detail["speakers"])


def test_notes_and_interrupted_recovery_are_durable(store: MeetingStore):
    meeting = store.create(create_request(audio_retention_days=1))
    store.transition(meeting["id"], "recording")
    store.add_audio_chunk(
        meeting["id"],
        source="microphone",
        sequence=0,
        relative_path="recovered-mic.wav",
        started_at_ms=0,
        ended_at_ms=1_000,
        sha256="a" * 64,
    )
    assert store.add_note(meeting["id"], "Send the launch brief", at_ms=12_500)["atMs"] == 12_500
    assert store.notes(meeting["id"])[0]["body"] == "Send the launch brief"
    assert store.recover_interrupted() == 1
    recovered = store.get(meeting["id"])
    assert recovered["state"] == "interrupted"
    assert recovered["errorCode"] == "process_interrupted"
    assert recovered["endedAt"]
    after_retention = datetime.fromisoformat(recovered["endedAt"]) + timedelta(days=2)
    assert store.expired_audio_meetings(now=after_retention) == [meeting["id"]]


def test_analysis_recovery_preserves_canonical_phase_for_analysis_only_retry(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    store.transition(meeting["id"], "finalizing")
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "canonical-before-analysis-crash",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "The durable canonical transcript remains available.",
                "speakerLabel": "Speaker 1",
                "alignmentQuality": "provider_segment",
                "isFinal": True,
            }
        ],
    )
    store.transition(meeting["id"], "analyzing")
    store.set_processing_progress(
        meeting["id"],
        phase="analysis",
        progress=0.83,
        status="Generating cited analysis",
    )

    assert store.recover_interrupted() == 1
    recovered = store.get(meeting["id"])
    assert recovered["state"] == "analysis_failed"
    assert recovered["errorCode"] == "process_interrupted_during_analysis"
    assert recovered["processingProgress"] is None
    assert store.detail(meeting["id"])["segments"][0]["id"] == ("canonical-before-analysis-crash")


@pytest.mark.parametrize("phase", ["stopping", "finalizing"])
def test_finalization_recovery_never_reopens_capture(store: MeetingStore, phase: str):
    meeting = store.create(create_request())
    store.transition(meeting["id"], "recording")
    store.transition(meeting["id"], "stopping")
    if phase == "finalizing":
        store.transition(meeting["id"], "finalizing")
        store.set_processing_progress(
            meeting["id"],
            phase="finalize",
            progress=0.42,
            status="Creating canonical transcript",
        )

    assert store.recover_interrupted() == 1
    recovered = store.get(meeting["id"])
    assert recovered["state"] == "finalization_failed"
    assert recovered["errorCode"] == "process_interrupted_during_finalization"
    assert "saved audio is intact" in recovered["errorMessage"]
    assert recovered["processingProgress"] is None


def test_delivery_persistence_keeps_only_sanitized_request_metadata(store: MeetingStore):
    meeting = store.create(create_request())
    delivery = claim_delivery(
        store,
        meeting["id"],
        target="https://example.com/hooks/meeting",
        request_payload={"previewHash": "abc", "byteSize": 42},
    )
    updated = store.update_delivery(delivery["id"], status="delivered", response_payload={"httpStatus": 204})
    assert updated["status"] == "delivered"
    assert updated["request"] == {"previewHash": "abc", "byteSize": 42}
    assert updated["response"] == {"httpStatus": 204}


def test_delivery_confirmation_is_atomically_consumed_once(store: MeetingStore):
    meeting = store.create(create_request())
    fingerprint = "a" * 64
    token = store.create_delivery_confirmation(
        meeting["id"],
        fingerprint=fingerprint,
    )
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return store.claim_delivery_confirmation(
            meeting["id"],
            confirmation_token=token,
            fingerprint=fingerprint,
            kind="webhook",
            target="https://example.com/hook",
            request_payload={"previewHash": token, "byteSize": 42},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _index: claim(), range(2)))

    deliveries = [delivery for delivery, _claimed in results]
    assert sorted(claimed for _delivery, claimed in results) == [False, True]
    assert {delivery["id"] for delivery in deliveries} == {deliveries[0]["id"]}
    assert deliveries[0]["idempotencyKey"] == token
    assert len(store.deliveries(meeting["id"])) == 1


def test_delivery_confirmation_replay_survives_store_restart(store: MeetingStore):
    meeting = store.create(create_request())
    fingerprint = "b" * 64
    token = store.create_delivery_confirmation(
        meeting["id"],
        fingerprint=fingerprint,
    )
    first, claimed = store.claim_delivery_confirmation(
        meeting["id"],
        confirmation_token=token,
        fingerprint=fingerprint,
        kind="webhook",
        target="https://example.com/hook",
        request_payload={"previewHash": token},
    )
    assert claimed is True

    replay, claimed_again = MeetingStore().claim_delivery_confirmation(
        meeting["id"],
        confirmation_token=token,
        fingerprint=fingerprint,
        kind="webhook",
        target="https://example.com/hook",
        request_payload={"previewHash": token},
    )

    assert claimed_again is False
    assert replay["id"] == first["id"]


def test_recover_interrupted_marks_claimed_delivery_outcome_unknown(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    fingerprint = "c" * 64
    token = store.create_delivery_confirmation(
        meeting["id"],
        fingerprint=fingerprint,
    )
    delivery, claimed = store.claim_delivery_confirmation(
        meeting["id"],
        confirmation_token=token,
        fingerprint=fingerprint,
        kind="webhook",
        target="https://example.com/hook",
        request_payload={"previewHash": token},
    )
    assert claimed is True
    assert delivery["status"] == "sending"

    assert store.recover_interrupted() == 1

    recovered, claimed_again = store.claim_delivery_confirmation(
        meeting["id"],
        confirmation_token=token,
        fingerprint=fingerprint,
        kind="webhook",
        target="https://example.com/hook",
        request_payload={"previewHash": token},
    )
    assert claimed_again is False
    assert recovered["status"] == "outcome_unknown"
    assert recovered["errorMessage"] == "process_interrupted_during_delivery"


def test_audio_gap_advances_resume_offset(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_audio_chunk(
        meeting["id"],
        source="microphone",
        sequence=0,
        relative_path="m.wav",
        started_at_ms=0,
        ended_at_ms=1_000,
    )
    store.add_audio_gap(meeting["id"], source="all", started_at_ms=1_000, ended_at_ms=1_750, reason="pause")
    assert store.next_audio_offset_ms(meeting["id"], "microphone") == 1_750
    assert store.detail(meeting["id"])["audioGaps"][0]["reason"] == "pause"


def test_resume_offset_across_tracks_ignores_prepared_chunks_and_other_meetings(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    assert store.next_audio_offset_ms(meeting_id) == 0
    for source, end_ms, state in (
        ("microphone", 500, "complete"),
        ("system", 1200, "complete"),
        ("mic_clean", 2000, "prepared"),
    ):
        store.add_audio_chunk(
            meeting_id,
            source=source,
            sequence=0,
            relative_path=f"{source}.wav",
            started_at_ms=0,
            ended_at_ms=end_ms,
            state=state,
        )
    assert store.next_audio_offset_ms(meeting_id) == 1200
    store.add_audio_gap(meeting_id, source="microphone", started_at_ms=500, ended_at_ms=1500, reason="pause")
    assert store.next_audio_offset_ms(meeting_id, "system") == 1200
    assert store.next_audio_offset_ms(meeting_id) == 1500
    store.add_audio_gap(meeting_id, source="all", started_at_ms=1500, ended_at_ms=1750, reason="pause")
    assert store.next_audio_offset_ms(meeting_id) == store.next_audio_offset_ms(meeting_id, "system") == 1750
    assert store.next_audio_offset_ms("other") == 0


def test_audio_checkpoint_atomically_snapshots_final_live_transcript(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "live-early",
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 1_000,
                "endMs": 9_000,
                "text": "First durable statement.",
                "speakerLabel": "You",
                "alignmentQuality": "exact_word",
                "isFinal": True,
            },
            {
                "id": "live-late",
                "revision": "live",
                "source": "system",
                "sequence": 0,
                "startMs": 34_000,
                "endMs": 42_000,
                "text": "Second durable statement.",
                "speakerLabel": "Speaker 1",
                "isFinal": True,
            },
        ],
    )

    for source in ("microphone", "system", "mic_clean"):
        store.add_audio_chunk(
            meeting["id"],
            source=source,
            sequence=0,
            relative_path=f"{source}-0.wav",
            started_at_ms=0,
            ended_at_ms=30_000,
            sha256=source * 8,
        )
    first = store.transcript_checkpoints(meeting["id"])[0]
    assert first["cutoffMs"] == 30_000
    assert first["segmentCount"] == 1
    assert first["sources"] == ["mic_clean", "microphone", "system"]
    assert store.detail(meeting["id"], revision="live")["segments"][0]["durationMs"] == 8_000

    store.add_audio_chunk(
        meeting["id"],
        source="microphone",
        sequence=1,
        relative_path="microphone-1.wav",
        started_at_ms=30_000,
        ended_at_ms=60_000,
        sha256="b" * 64,
    )
    second = store.transcript_checkpoints(meeting["id"])[1]
    # Microphone and system are independently durable. The fast microphone
    # track must not make the late system segment recoverable yet.
    assert second["cutoffMs"] == 30_000
    assert second["segmentCount"] == 1
    assert second["frontiers"]["logical"] == {
        "microphone": 60_000,
        "system": 30_000,
    }
    row = (
        database._get_connection()
        .execute(
            "SELECT snapshot_json,snapshot_sha256 FROM meeting_transcript_checkpoints WHERE meeting_id=? AND sequence=1",
            (meeting["id"],),
        )
        .fetchone()
    )
    payload = json.loads(row["snapshot_json"])
    assert payload["schemaVersion"] == 3
    assert payload["kind"] == "delta"
    assert payload["baseSequence"] == 0
    assert payload["segments"] == []
    assert payload["totalSegmentCount"] == 1
    assert hashlib.sha256(row["snapshot_json"].encode("utf-8")).hexdigest() == row["snapshot_sha256"]

    store.add_audio_chunk(
        meeting["id"],
        source="system",
        sequence=1,
        relative_path="system-1.wav",
        started_at_ms=30_000,
        ended_at_ms=50_000,
        sha256="f" * 64,
    )
    completed_second = store.transcript_checkpoints(meeting["id"])[1]
    assert completed_second["cutoffMs"] == 50_000
    assert completed_second["segmentCount"] == 2
    updated_payload = json.loads(
        database._get_connection()
        .execute(
            "SELECT snapshot_json FROM meeting_transcript_checkpoints WHERE meeting_id=? AND sequence=1",
            (meeting["id"],),
        )
        .fetchone()["snapshot_json"]
    )
    assert [item["id"] for item in updated_payload["segments"]] == ["live-late"]


def test_checkpoint_failure_rolls_back_matching_audio_chunk(store: MeetingStore):
    meeting = store.create(create_request())
    with database._get_connection() as conn:
        conn.execute(
            """CREATE TRIGGER reject_checkpoint BEFORE INSERT ON meeting_transcript_checkpoints
               BEGIN SELECT RAISE(ABORT, 'checkpoint rejected'); END"""
        )
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="checkpoint rejected"):
        store.add_audio_chunk(
            meeting["id"],
            source="system",
            sequence=0,
            relative_path="system-0.wav",
            started_at_ms=0,
            ended_at_ms=30_000,
            sha256="c" * 64,
        )
    assert store.audio_chunks(meeting["id"]) == []
    raw = (
        database._get_connection()
        .execute("SELECT state FROM meeting_audio_chunks WHERE meeting_id=?", (meeting["id"],))
        .fetchone()
    )
    assert raw["state"] == "prepared"


def test_recovery_restores_missing_segments_from_latest_valid_checkpoint(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "durable-live",
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 2_000,
                "endMs": 8_000,
                "text": "This survives the crash.",
                "speakerLabel": "You",
                "alignmentQuality": "provider_segment",
                "isFinal": True,
            },
        ],
    )
    store.add_audio_chunk(
        meeting["id"],
        source="microphone",
        sequence=0,
        relative_path="microphone-0.wav",
        started_at_ms=0,
        ended_at_ms=30_000,
        sha256="d" * 64,
    )
    with database._get_connection() as conn:
        conn.execute("DELETE FROM meeting_segments WHERE id='durable-live'")
        conn.commit()

    assert store.recover_interrupted() == 1
    restored = store.detail(meeting["id"], revision="live")["segments"]
    assert [(item["id"], item["text"]) for item in restored] == [("durable-live", "This survives the crash.")]
    assert restored[0]["alignmentQuality"] == "provider_segment"


def _build_checkpoint_timeline(store: MeetingStore, meeting_id: str, *, count: int) -> None:
    store.add_segments(
        meeting_id,
        [
            {
                "id": f"long-{meeting_id[:6]}-{sequence:04d}",
                "revision": "live",
                "source": "microphone",
                "sequence": sequence,
                "startMs": sequence * 30_000 + 1_000,
                "endMs": sequence * 30_000 + 8_000,
                "text": f"Durable five-hour statement {sequence} with recovery evidence.",
                "speakerLabel": "You",
                "isFinal": True,
            }
            for sequence in range(count)
        ],
    )
    for sequence in range(count):
        store.add_audio_chunk(
            meeting_id,
            source="microphone",
            sequence=sequence,
            relative_path=f"microphone-{sequence}.wav",
            started_at_ms=sequence * 30_000,
            ended_at_ms=(sequence + 1) * 30_000,
            sha256=f"{sequence:064x}"[-64:],
        )


def test_live_checkpoint_does_not_redecode_deltas_or_rewrite_pruned_history(store: MeetingStore, monkeypatch):
    meeting_id = store.create(create_request())["id"]
    _build_checkpoint_timeline(store, meeting_id, count=43)
    conn = database._get_connection()
    conn.executescript(
        """CREATE TEMP TABLE rewritten_checkpoints(sequence INTEGER);
           CREATE TEMP TRIGGER count_rewrites AFTER UPDATE ON meeting_transcript_checkpoints
           WHEN OLD.snapshot_json=NEW.snapshot_json AND OLD.snapshot_json LIKE '%"kind":"pruned"%'
           BEGIN INSERT INTO rewritten_checkpoints VALUES (NEW.sequence); END;"""
    )
    decoded = []
    loads = meeting_store_audio._loads

    def track_decode(raw, fallback):
        payload = loads(raw, fallback)
        if isinstance(payload, dict) and "kind" in payload:
            decoded.append(payload["kind"])
        return payload

    monkeypatch.setattr(meeting_store_audio, "_loads", track_decode)
    for source in ("system", "mic_clean"):
        store.add_audio_chunk(
            meeting_id,
            source=source,
            sequence=42,
            relative_path=f"{source}-42.wav",
            started_at_ms=42 * 30_000,
            ended_at_ms=43 * 30_000,
        )
    assert conn.execute("SELECT COUNT(*) FROM rewritten_checkpoints").fetchone()[0] == 0
    assert decoded == []
    last = conn.execute("SELECT snapshot_json FROM meeting_transcript_checkpoints WHERE sequence=42").fetchone()
    payload = json.loads(last[0])
    assert (payload["baseSequence"], payload["fallbackBaseSequence"]) == (40, 20)
    assert payload["totalSegmentCount"] == 43


@pytest.mark.parametrize("damage", ["snapshot_json='{}'", "segment_count=999", "frontiers_json='{}'"])
def test_warm_checkpoint_revalidates_bases_before_pruning(store: MeetingStore, damage: str):
    meeting_id = store.create(create_request())["id"]
    _build_checkpoint_timeline(store, meeting_id, count=40)
    conn = database._get_connection()
    with conn:
        conn.execute(f"UPDATE meeting_transcript_checkpoints SET {damage} WHERE sequence=20")
    for sequence in (40, 41):
        store.add_audio_chunk(
            meeting_id,
            source="microphone",
            sequence=sequence,
            relative_path=f"mic-{sequence}.wav",
            started_at_ms=sequence * 30_000,
            ended_at_ms=(sequence + 1) * 30_000,
        )
    last = conn.execute("SELECT snapshot_json FROM meeting_transcript_checkpoints WHERE sequence=41").fetchone()
    payload = json.loads(last[0])
    assert (payload["baseSequence"], payload["fallbackBaseSequence"]) == (40, 0)
    # Force recovery through the older surviving base.
    with conn:
        conn.execute("UPDATE meeting_transcript_checkpoints SET snapshot_json='broken' WHERE sequence=40")
        conn.execute("DELETE FROM meeting_segments WHERE meeting_id=?", (meeting_id,))
    store.recover_interrupted()
    assert len(store.detail(meeting_id, revision="live")["segments"]) == 40


def test_unclassified_legacy_checkpoint_remains_eligible_as_a_base(store: MeetingStore):
    meeting_id = store.create(create_request())["id"]
    _build_checkpoint_timeline(store, meeting_id, count=23)
    conn = database._get_connection()
    with conn:
        conn.execute("UPDATE meeting_transcript_checkpoints SET snapshot_kind=''")
    MeetingStore().add_audio_chunk(
        meeting_id,
        source="system",
        sequence=22,
        relative_path="system-22.wav",
        started_at_ms=22 * 30_000,
        ended_at_ms=23 * 30_000,
    )
    last = conn.execute("SELECT snapshot_json FROM meeting_transcript_checkpoints WHERE sequence=22").fetchone()
    payload = json.loads(last[0])
    assert (payload["baseSequence"], payload["fallbackBaseSequence"]) == (20, 0)


def test_five_hour_checkpoint_payload_growth_is_bounded_and_recovers_tail(
    store: MeetingStore,
):
    shorter = store.create(create_request(title="Two and a half hours"))
    _build_checkpoint_timeline(store, shorter["id"], count=300)
    shorter_bytes = int(
        database._get_connection()
        .execute(
            "SELECT SUM(length(snapshot_json)) FROM meeting_transcript_checkpoints WHERE meeting_id=?",
            (shorter["id"],),
        )
        .fetchone()[0]
    )
    store.transition(shorter["id"], "discarded")

    long_meeting = store.create(create_request(title="Five hours"))
    _build_checkpoint_timeline(store, long_meeting["id"], count=600)
    conn = database._get_connection()
    long_bytes = int(
        conn.execute(
            "SELECT SUM(length(snapshot_json)) FROM meeting_transcript_checkpoints WHERE meeting_id=?",
            (long_meeting["id"],),
        ).fetchone()[0]
    )
    latest = store.transcript_checkpoints(long_meeting["id"])[-1]

    assert latest["sequence"] == 599
    assert latest["cutoffMs"] == 18_000_000
    assert latest["segmentCount"] == 600
    assert long_bytes < shorter_bytes * 2.5

    with conn:
        conn.execute("DELETE FROM meeting_segments WHERE meeting_id=?", (long_meeting["id"],))
    store.recover_interrupted()
    restored = store.detail(long_meeting["id"], revision="live")["segments"]
    assert len(restored) == 600
    assert restored[-1]["endMs"] == 17_978_000


def test_delta_checkpoint_uses_redundant_base_when_latest_base_is_corrupt(
    store: MeetingStore,
):
    meeting = store.create(create_request(title="Redundant recovery"))
    _build_checkpoint_timeline(store, meeting["id"], count=26)
    conn = database._get_connection()
    latest_payload = json.loads(
        conn.execute(
            "SELECT snapshot_json FROM meeting_transcript_checkpoints WHERE meeting_id=? AND sequence=25",
            (meeting["id"],),
        ).fetchone()["snapshot_json"]
    )
    assert latest_payload["baseSequence"] == 20
    assert latest_payload["fallbackBaseSequence"] == 0

    with conn:
        conn.execute(
            "UPDATE meeting_transcript_checkpoints SET snapshot_json='corrupt' WHERE meeting_id=? AND sequence=20",
            (meeting["id"],),
        )
        conn.execute("DELETE FROM meeting_segments WHERE meeting_id=?", (meeting["id"],))

    store.recover_interrupted()
    restored = store.detail(meeting["id"], revision="live")["segments"]
    assert len(restored) == 26
    assert restored[-1]["id"].endswith("0025")


def test_recovery_uses_latest_commit_not_largest_stale_cutoff(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "mic-late",
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 50_000,
                "endMs": 55_000,
                "text": "Durable microphone tail.",
            },
            {
                "id": "system-safe",
                "revision": "live",
                "source": "system",
                "sequence": 0,
                "startMs": 10_000,
                "endMs": 15_000,
                "text": "Durable system start.",
            },
            {
                "id": "system-unsafe",
                "revision": "live",
                "source": "system",
                "sequence": 1,
                "startMs": 21_000,
                "endMs": 25_000,
                "text": "Not durable yet.",
            },
        ],
    )
    # Microphone advances to sequence 1 before the first system chunk arrives.
    # Its sequence-1 checkpoint initially has a larger scalar cutoff but becomes
    # stale as soon as system is known to be durable only through 20 seconds.
    store.add_audio_chunk(
        meeting["id"],
        source="microphone",
        sequence=0,
        relative_path="mic-0.wav",
        started_at_ms=0,
        ended_at_ms=30_000,
        sha256="1" * 64,
    )
    store.add_audio_chunk(
        meeting["id"],
        source="microphone",
        sequence=1,
        relative_path="mic-1.wav",
        started_at_ms=30_000,
        ended_at_ms=60_000,
        sha256="2" * 64,
    )
    store.add_audio_chunk(
        meeting["id"],
        source="system",
        sequence=0,
        relative_path="system-0.wav",
        started_at_ms=0,
        ended_at_ms=20_000,
        sha256="3" * 64,
    )
    with database._get_connection() as conn:
        conn.execute("DELETE FROM meeting_segments WHERE meeting_id=?", (meeting["id"],))
        conn.commit()

    assert store.recover_interrupted() == 1
    restored = store.detail(meeting["id"], revision="live")["segments"]
    assert {item["id"] for item in restored} == {"mic-late", "system-safe"}


def test_rejects_unknown_alignment_provenance(store: MeetingStore):
    meeting = store.create(create_request())

    with pytest.raises(ValueError, match="alignment quality"):
        store.add_segments(
            meeting["id"],
            [
                {
                    "revision": "live",
                    "source": "system",
                    "sequence": 0,
                    "startMs": 0,
                    "endMs": 1_000,
                    "text": "Unsupported provenance",
                    "alignmentQuality": "magic",
                }
            ],
        )


def test_migrates_legacy_segment_rows_to_conservative_estimated_quality(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "legacy-meetings.db")
    database.init_database()
    with database._get_connection() as conn:
        conn.execute(
            """CREATE TABLE meeting_segments (
               id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL, revision TEXT NOT NULL,
               source TEXT NOT NULL, provider_segment_id TEXT NOT NULL DEFAULT '',
               speaker_id TEXT, speaker_label TEXT NOT NULL DEFAULT '', start_ms INTEGER NOT NULL,
               end_ms INTEGER NOT NULL, text TEXT NOT NULL, confidence REAL,
               is_final INTEGER NOT NULL DEFAULT 1, sequence INTEGER NOT NULL,
               created_at TEXT NOT NULL, UNIQUE(meeting_id,revision,source,sequence))"""
        )
        conn.execute(
            """INSERT INTO meeting_segments
               (id,meeting_id,revision,source,start_ms,end_ms,text,sequence,created_at)
               VALUES ('legacy-segment','legacy-meeting','live','system',0,1000,'Legacy',0,'now')"""
        )
        conn.commit()

    legacy_store = MeetingStore()
    legacy_store.initialize()

    row = (
        database._get_connection()
        .execute("SELECT alignment_quality FROM meeting_segments WHERE id='legacy-segment'")
        .fetchone()
    )
    assert row["alignment_quality"] == "estimated"
    database._close_all_connections()


def test_migrates_checkpoint_frontiers_additively(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "legacy-checkpoints.db")
    database.init_database()
    with database._get_connection() as conn:
        conn.execute("DROP TABLE IF EXISTS meeting_transcript_checkpoints")
        conn.execute(
            """CREATE TABLE meeting_transcript_checkpoints (
               id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL, sequence INTEGER NOT NULL,
               cutoff_ms INTEGER NOT NULL, segment_count INTEGER NOT NULL DEFAULT 0,
               sources_json TEXT NOT NULL DEFAULT '[]', snapshot_json TEXT NOT NULL DEFAULT '[]',
               snapshot_sha256 TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
               UNIQUE(meeting_id,sequence))"""
        )
        conn.commit()

    legacy_store = MeetingStore()
    legacy_store.initialize()

    columns = {
        row["name"] for row in database._get_connection().execute("PRAGMA table_info(meeting_transcript_checkpoints)")
    }
    assert {"frontiers_json", "commit_ordinal", "snapshot_kind"} <= columns
    database._close_all_connections()


def test_migrates_audio_track_manifest_additively_and_idempotently(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "legacy-audio-assets.db")
    database.init_database()
    with database._get_connection() as conn:
        conn.execute(
            """CREATE TABLE meeting_audio_assets (
               id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL, kind TEXT NOT NULL,
               relative_path TEXT NOT NULL, codec TEXT NOT NULL DEFAULT '',
               sample_rate INTEGER, channels INTEGER, duration_ms INTEGER,
               byte_size INTEGER, sha256 TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
               UNIQUE(meeting_id,kind,relative_path))"""
        )
        conn.commit()

    legacy_store = MeetingStore()
    legacy_store.initialize()
    legacy_store.initialize()

    columns = {row["name"] for row in database._get_connection().execute("PRAGMA table_info(meeting_audio_assets)")}
    assert {"track_manifest_version", "track_manifest_json", "equality_verified"} <= columns
    database._close_all_connections()


def test_add_audio_asset_validates_manifest_and_stream_channel_semantics(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    manifest = [
        {
            "source": "system",
            "streamIndex": 0,
            "codec": "flac",
            "sampleRate": 16_000,
            "channels": 1,
            "timelineOriginMs": 0,
            "durationMs": 1_000,
            "sampleCount": 16_000,
            "pcmSha256": "c" * 64,
            "equalityVerified": True,
        }
    ]
    asset = store.add_audio_asset(
        meeting["id"],
        kind="multitrack_flac",
        relative_path=f"{meeting['id']}/final/meeting-tracks.mka",
        codec="flac",
        sample_rate=16_000,
        channels=1,
        duration_ms=1_000,
        byte_size=128,
        sha256="a" * 64,
        track_manifest=manifest,
        equality_verified=True,
    )
    assert asset["trackManifestVersion"] == 2
    assert asset["trackManifest"] == manifest
    assert asset["equalityVerified"] is True

    with pytest.raises(ValueError, match="channels do not match"):
        store.add_audio_asset(
            meeting["id"],
            kind="invalid_channels",
            relative_path=f"{meeting['id']}/final/invalid.mka",
            codec="flac",
            sample_rate=16_000,
            # Two mono streams are not one two-channel stream.
            channels=2,
            duration_ms=1_000,
            byte_size=128,
            sha256="b" * 64,
            track_manifest=manifest,
        )

    for unsafe_path in ("C:drive-relative.mka", "folder//asset.mka", "folder/./asset.mka", "bad\0name.mka"):
        with pytest.raises(ValueError, match="relative and traversal-free"):
            store.add_audio_asset(
                meeting["id"],
                kind="unsafe_path",
                relative_path=unsafe_path,
                codec="flac",
                sample_rate=16_000,
                channels=1,
                duration_ms=1_000,
                byte_size=128,
                sha256="d" * 64,
                track_manifest=manifest,
            )


def test_recovery_ignores_corrupt_checkpoint_snapshot(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "not-restored",
                "revision": "live",
                "source": "system",
                "sequence": 0,
                "startMs": 1_000,
                "endMs": 4_000,
                "text": "Corrupt copy",
                "isFinal": True,
            },
        ],
    )
    store.add_audio_chunk(
        meeting["id"],
        source="system",
        sequence=0,
        relative_path="system-0.wav",
        started_at_ms=0,
        ended_at_ms=30_000,
        sha256="e" * 64,
    )
    with database._get_connection() as conn:
        conn.execute("DELETE FROM meeting_segments WHERE id='not-restored'")
        conn.execute(
            "UPDATE meeting_transcript_checkpoints SET snapshot_json='[]' WHERE meeting_id=?",
            (meeting["id"],),
        )
        conn.commit()

    assert store.recover_interrupted() == 1
    assert store.detail(meeting["id"], revision="live")["segments"] == []


def test_workspace_note_upsert_and_action_item_edits_survive_regeneration(store: MeetingStore):
    meeting = store.create(create_request())
    first = store.put_note(meeting["id"], "workspace", "First draft", at_ms=500)
    second = store.put_note(meeting["id"], "workspace", "Saved automatically", at_ms=750)
    assert first["createdAt"] == second["createdAt"]
    assert store.notes(meeting["id"])[0]["body"] == "Saved automatically"

    cleared = store.put_note(meeting["id"], "workspace", "", at_ms=800)
    assert cleared["body"] == ""
    assert store.notes(meeting["id"]) == []
    store.put_note(meeting["id"], "workspace", "Saved automatically", at_ms=850)

    analysis = {
        "actionItems": [
            {
                "id": "action-1",
                "text": "Send launch brief",
                "owner": None,
                "dueDate": None,
                "status": "open",
                "segmentIds": ["segment-1"],
            },
            {
                "id": "action-2",
                "text": "Book the room",
                "owner": None,
                "dueDate": None,
                "status": "open",
                "segmentIds": ["segment-1"],
            },
        ]
    }
    store.save_output(meeting["id"], kind="analysis", payload=analysis)
    edited = store.update_action_item(meeting["id"], "action-1", {"owner": "Alex", "status": "done"})
    assert edited["owner"] == "Alex"
    assert edited["status"] == "done"
    assert edited["userModified"] is True

    analysis["actionItems"] = [
        {
            **analysis["actionItems"][0],
            "text": "Model replacement",
        },
        {
            "id": "action-3",
            "text": "Publish notes",
            "owner": None,
            "dueDate": None,
            "status": "open",
            "segmentIds": ["segment-1"],
        },
    ]
    store.save_output(meeting["id"], kind="analysis", payload=analysis)
    items = {item["id"]: item for item in store.detail(meeting["id"])["actionItems"]}
    persisted = items["action-1"]
    assert persisted["text"] == "Send launch brief"
    assert persisted["status"] == "done"
    assert persisted["provenance"] == "carried_user"
    assert {item["text"] for item in items.values()} == {
        "Send launch brief",
        "Model replacement",
        "Publish notes",
    }
    replacement = next(item for item in items.values() if item["text"] == "Model replacement")
    assert replacement["id"] != "action-1"
    assert replacement["provenance"] == "automatic"
    assert items["action-3"]["provenance"] == "automatic"

    # A retry of the same analysis reuses the deterministic collision ID
    # instead of churning rows or creating another copy.
    store.save_output(meeting["id"], kind="analysis", payload=analysis)
    retried = store.detail(meeting["id"])["actionItems"]
    assert {item["id"] for item in retried} == set(items)
    assert [item["text"] for item in retried].count("Model replacement") == 1


def test_action_owner_links_to_speaker_and_follows_later_rename(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "segment-owner",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Speaker 1",
                "startMs": 1_453_000,
                "endMs": 1_460_000,
                "text": "Alex sends the invitation.",
                "isFinal": True,
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    store.rename_speaker(meeting["id"], speaker["id"], "Alex")
    store.save_output(
        meeting["id"],
        kind="analysis",
        payload={
            "actionItems": [
                {
                    "id": "action-owner",
                    "text": "Send the invitation",
                    "owner": "Alex",
                    "dueDate": None,
                    "status": "open",
                    "segmentIds": ["segment-owner"],
                }
            ]
        },
    )

    linked = store.detail(meeting["id"])["actionItems"][0]
    assert linked["ownerSpeakerId"] == speaker["id"]
    assert linked["owner"] == "Alex"

    store.rename_speaker(meeting["id"], speaker["id"], "Alexander Immler")
    renamed = store.detail(meeting["id"])["actionItems"][0]
    assert renamed["ownerSpeakerId"] == speaker["id"]
    assert renamed["owner"] == "Alexander Immler"


def test_action_owner_migration_backfills_existing_unambiguous_speaker(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "segment-owner-migration",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Speaker 1",
                "startMs": 1000,
                "endMs": 2000,
                "text": "Alex owns the follow-up.",
                "isFinal": True,
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    store.rename_speaker(meeting["id"], speaker["id"], "Alex")
    store.save_output(
        meeting["id"],
        kind="analysis",
        payload={
            "actionItems": [
                {
                    "id": "legacy-owner",
                    "text": "Prepare follow-up",
                    "owner": "Alex",
                    "segmentIds": ["segment-owner-migration"],
                }
            ]
        },
    )

    database._close_all_connections()
    with sqlite3.connect(database._DB_PATH) as conn:
        conn.execute("ALTER TABLE meeting_action_items DROP COLUMN owner_speaker_id")
    store.initialize()

    migrated = store.detail(meeting["id"])["actionItems"][0]
    assert migrated["ownerSpeakerId"] == speaker["id"]
    store.rename_speaker(meeting["id"], speaker["id"], "Alexander")
    assert store.detail(meeting["id"])["actionItems"][0]["owner"] == "Alexander"


def test_workspace_note_write_generation_wins_independent_of_arrival_order(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    barrier = Barrier(2)

    def write(body: str, generation: int):
        barrier.wait(timeout=5)
        return store.put_note(
            meeting["id"],
            "workspace",
            body,
            writer_id="writer_generation_test",
            write_generation=generation,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        older = executor.submit(write, "older A", 1)
        newer = executor.submit(write, "newer B", 2)
        responses = [older.result(timeout=5), newer.result(timeout=5)]

    assert store.notes(meeting["id"])[0]["body"] == "newer B"
    assert max(response["writeGeneration"] for response in responses) == 2
    assert any(response["writeApplied"] is True and response["writeGeneration"] == 2 for response in responses)


def test_workspace_note_write_head_survives_restart_and_writer_change(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    applied = store.put_note(
        meeting["id"],
        "workspace",
        "new view",
        writer_id="writer_new_view_123",
        write_generation=20,
    )
    assert applied["writeApplied"] is True

    database._close_all_connections()
    restarted = MeetingStore()
    restarted.initialize()
    stale = restarted.put_note(
        meeting["id"],
        "workspace",
        "late old keepalive",
        writer_id="writer_old_view_123",
        write_generation=19,
    )

    assert stale["writeApplied"] is False
    assert stale["writeGeneration"] == 20
    assert stale["body"] == "new view"
    assert restarted.notes(meeting["id"])[0]["body"] == "new view"
    with database._get_connection() as conn:
        head_count = conn.execute(
            """SELECT COUNT(*) AS count FROM meeting_note_write_heads
               WHERE meeting_id=? AND note_id='workspace'""",
            (meeting["id"],),
        ).fetchone()["count"]
    assert head_count == 1


def test_workspace_note_generation_replay_is_idempotent_including_delete(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    first = store.put_note(
        meeting["id"],
        "workspace",
        "saved once",
        writer_id="writer_replay_test",
        write_generation=1,
    )
    replay = store.put_note(
        meeting["id"],
        "workspace",
        "must not replace",
        writer_id="writer_replay_test",
        write_generation=1,
    )
    deleted = store.put_note(
        meeting["id"],
        "workspace",
        "",
        writer_id="writer_replay_test",
        write_generation=2,
    )
    stale_after_delete = store.put_note(
        meeting["id"],
        "workspace",
        "must not resurrect",
        writer_id="writer_replay_test",
        write_generation=1,
    )

    assert first["writeApplied"] is True
    assert replay["writeApplied"] is False
    assert replay["body"] == "saved once"
    assert deleted["writeApplied"] is True
    assert stale_after_delete["writeApplied"] is False
    assert stale_after_delete["writeGeneration"] == 2
    assert stale_after_delete["body"] == ""
    assert store.notes(meeting["id"]) == []


def test_meeting_note_utf8_size_limit_is_shared_by_add_and_put(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    exact_limit = "ü" * (MAX_MEETING_NOTE_BODY_UTF8_BYTES // 2)
    assert store.put_note(meeting["id"], "workspace", exact_limit)["body"] == exact_limit

    too_large = exact_limit + "a"
    with pytest.raises(ValueError, match="48 KiB"):
        store.put_note(meeting["id"], "workspace", too_large)
    with pytest.raises(ValueError, match="48 KiB"):
        store.add_note(meeting["id"], too_large)


def test_workspace_note_id_is_scoped_to_each_meeting(store: MeetingStore):
    first_meeting = store.create(create_request(title="First"))
    store.transition(first_meeting["id"], "discarded")
    second_meeting = store.create(create_request(title="Second"))

    store.put_note(first_meeting["id"], "workspace", "First workspace")
    store.put_note(second_meeting["id"], "workspace", "Second workspace")

    assert store.notes(first_meeting["id"])[0]["body"] == "First workspace"
    assert store.notes(second_meeting["id"])[0]["body"] == "Second workspace"


def test_meeting_note_primary_key_migration_preserves_legacy_rows_and_index(
    store: MeetingStore,
):
    first_meeting = store.create(create_request(title="Legacy first"))
    store.transition(first_meeting["id"], "discarded")
    second_meeting = store.create(create_request(title="Legacy second"))
    now = "2026-07-27T12:00:00Z"

    conn = database._get_connection()
    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.executescript(
        """
        DROP TABLE meeting_notes;
        CREATE TABLE meeting_notes (
            id TEXT PRIMARY KEY,
            meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
            body TEXT NOT NULL,
            at_ms INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_meeting_notes_updated_at_test
            ON meeting_notes(updated_at);
        CREATE TRIGGER meeting_notes_insert_test
        AFTER INSERT ON meeting_notes BEGIN
            SELECT 1;
        END;
        """
    )
    conn.execute(
        """INSERT INTO meeting_notes(
               id,meeting_id,body,at_ms,created_at,updated_at
           ) VALUES (?,?,?,?,?,?)""",
        ("workspace", first_meeting["id"], "Legacy workspace", None, now, now),
    )
    conn.execute(
        """INSERT INTO meeting_notes(
               id,meeting_id,body,at_ms,created_at,updated_at
           ) VALUES (?,?,?,?,?,?)""",
        ("legacy-second", second_meeting["id"], "Legacy second", 25, now, now),
    )
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON")

    store.initialize()
    store.initialize()

    pk_columns = [
        row["name"]
        for row in sorted(
            (row for row in conn.execute("PRAGMA table_info(meeting_notes)") if row["pk"]),
            key=lambda row: row["pk"],
        )
    ]
    assert pk_columns == ["meeting_id", "id"]
    assert store.notes(first_meeting["id"])[0]["body"] == "Legacy workspace"
    assert store.notes(second_meeting["id"])[0]["body"] == "Legacy second"
    preserved_objects = {
        row["name"]
        for row in conn.execute(
            """SELECT name FROM sqlite_master
               WHERE tbl_name='meeting_notes'
                 AND type IN ('index','trigger')"""
        )
    }
    assert "idx_meeting_notes_updated_at_test" in preserved_objects
    assert "meeting_notes_insert_test" in preserved_objects
    foreign_keys = conn.execute("PRAGMA foreign_key_list(meeting_notes)").fetchall()
    assert any(
        row["table"] == "meetings" and row["from"] == "meeting_id" and row["on_delete"] == "CASCADE"
        for row in foreign_keys
    )
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    store.put_note(second_meeting["id"], "workspace", "Second workspace")
    assert store.notes(first_meeting["id"])[0]["body"] == "Legacy workspace"
    assert {note["body"] for note in store.notes(second_meeting["id"])} == {
        "Legacy second",
        "Second workspace",
    }


def test_reanalysis_matches_edited_action_when_citations_expand_and_keeps_new_action(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    original_id = stable_analysis_item_id("action", "Send launch brief", ["segment-1"])
    store.save_output(
        meeting["id"],
        kind="analysis",
        payload={
            "actionItems": [
                {
                    "id": original_id,
                    "text": "Send launch brief",
                    "owner": None,
                    "dueDate": None,
                    "status": "open",
                    "segmentIds": ["segment-1"],
                }
            ],
        },
    )
    store.update_action_item(meeting["id"], original_id, {"owner": "Alex", "status": "done"})

    expanded_id = stable_analysis_item_id("action", "Send launch brief", ["segment-1", "segment-2"])
    new_id = stable_analysis_item_id("action", "Book customer review", ["segment-2"])
    assert expanded_id != original_id
    store.save_output(
        meeting["id"],
        kind="analysis",
        payload={
            "actionItems": [
                {
                    "id": new_id,
                    "text": "Book customer review",
                    "owner": None,
                    "dueDate": None,
                    "status": "open",
                    "segmentIds": ["segment-2"],
                },
                {
                    "id": expanded_id,
                    "text": "Send launch brief.",
                    "owner": None,
                    "dueDate": None,
                    "status": "open",
                    "segmentIds": ["segment-2", "segment-1"],
                },
            ],
        },
    )

    items = {item["id"]: item for item in store.detail(meeting["id"])["actionItems"]}
    assert set(items) == {original_id, new_id}
    assert items[original_id]["owner"] == "Alex"
    assert items[original_id]["status"] == "done"
    assert items[original_id]["provenance"] == "carried_user"
    assert items[original_id]["segmentIds"] == ["segment-1", "segment-2"]
    assert items[new_id]["provenance"] == "automatic"


def test_analysis_output_and_action_items_roll_back_atomically(store: MeetingStore, monkeypatch):
    meeting = store.create(create_request())
    first = {
        "executiveSummary": "First",
        "actionItems": [
            {
                "id": "action-1",
                "text": "Keep this",
                "owner": None,
                "dueDate": None,
                "status": "open",
                "segmentIds": [],
            }
        ],
    }
    store.save_output(meeting["id"], kind="analysis", payload=first)

    def fail_sync(*_args, **_kwargs):
        raise RuntimeError("injected action item write failure")

    monkeypatch.setattr(store, "_sync_action_items_conn", fail_sync)
    with pytest.raises(RuntimeError, match="injected action item write failure"):
        store.save_output(
            meeting["id"],
            kind="analysis",
            payload={"executiveSummary": "Second", "actionItems": []},
        )

    detail = store.detail(meeting["id"])
    assert detail["outputs"][0]["payload"]["executiveSummary"] == "First"
    assert [item["id"] for item in detail["actionItems"]] == ["action-1"]


def test_meeting_fts_indexes_canonical_segments_and_returns_timeline_neighbors(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "before",
                "revision": "canonical",
                "source": "mixed",
                "sequence": 0,
                "startMs": 0,
                "endMs": 5_000,
                "text": "We reviewed the agenda.",
            },
            {
                "id": "match",
                "revision": "canonical",
                "source": "mixed",
                "sequence": 1,
                "startMs": 6_000,
                "endMs": 12_000,
                "text": "The launch date is September ninth.",
            },
            {
                "id": "after",
                "revision": "canonical",
                "source": "mixed",
                "sequence": 2,
                "startMs": 13_000,
                "endMs": 18_000,
                "text": "Alex will notify the customer.",
            },
        ],
    )
    results = store.search_segments(meeting["id"], "launch date")
    assert [item["id"] for item in results] == ["before", "match", "after"]
    assert store.search_segments(meeting["id"], "unfindablephrase") == []


def test_meeting_fts_falls_back_to_live_revision_before_finalization(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "live-search",
                "revision": "live",
                "source": "microphone",
                "sequence": 0,
                "startMs": 2_000,
                "endMs": 3_500,
                "text": "Checkpoint search is available live.",
                "speakerLabel": "You",
                "isFinal": True,
            }
        ],
    )
    results = store.search_segments(meeting["id"], "checkpoint search")
    assert [(item["id"], item["durationMs"]) for item in results] == [("live-search", 1_500)]


def test_voice_profile_matching_requires_two_independent_segments_before_auto_name(store: MeetingStore):
    first = store.create(create_request(title="First"))
    store.add_segments(
        first["id"],
        [
            {
                "id": "first-a",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 3000,
                "text": "Hello",
                "speakerLabel": "Speaker 1",
            },
            {
                "id": "first-b",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "startMs": 3000,
                "endMs": 6000,
                "text": "Again",
                "speakerLabel": "Speaker 1",
            },
        ],
    )
    speaker = store.detail(first["id"])["speakers"][0]
    vector = [0.0] * 256
    vector[0] = 1.0
    created = store.register_speaker_embedding(first["id"], speaker["id"], "first-a", vector)
    store.register_speaker_embedding(first["id"], speaker["id"], "first-b", vector)
    assert created["matched"] is False
    store.rename_speaker(first["id"], speaker["id"], "Taylor")
    store.transition(first["id"], "capture_failed")

    second = store.create(create_request(title="Second"))
    store.add_segments(
        second["id"],
        [
            {
                "id": "second-a",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 3000,
                "text": "Hello",
                "speakerLabel": "Speaker A",
            },
            {
                "id": "second-b",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "startMs": 3000,
                "endMs": 6000,
                "text": "Again",
                "speakerLabel": "Speaker A",
            },
        ],
    )
    second_speaker = store.detail(second["id"])["speakers"][0]
    first_match = store.register_speaker_embedding(second["id"], second_speaker["id"], "second-a", vector)
    assert first_match["profileId"] == created["profileId"]
    assert first_match["autoNamed"] is False
    second_match = store.register_speaker_embedding(second["id"], second_speaker["id"], "second-b", vector)
    assert second_match["autoNamed"] is True
    assert store.detail(second["id"])["segments"][0]["speakerLabel"] == "Taylor"


def test_confirmed_outlook_participant_is_atomic_and_manual_rename_clears_link(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "speaker-segment",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 3_000,
                "text": "Hello",
                "speakerLabel": "Speaker 1",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]

    assignment = store.assign_speaker_participant(
        meeting["id"],
        speaker["id"],
        {"name": "", "address": "person@example.com"},
        source="account",
    )
    assert assignment["confirmedAttendee"] == {
        "name": "person@example.com",
        "address": "person@example.com",
    }
    detail = store.detail(meeting["id"])
    assert detail["speakers"][0]["participantLinkSource"] == "account"
    assert detail["speakers"][0]["confirmedAttendee"]["address"] == "person@example.com"
    assert detail["segments"][0]["speakerLabel"] == "person@example.com"

    store.rename_speaker(meeting["id"], speaker["id"], "Shared microphone")
    renamed = store.detail(meeting["id"])
    assert renamed["speakers"][0]["confirmedAttendee"] is None
    assert renamed["speakers"][0]["participantLinkSource"] == ""
    assert renamed["segments"][0]["speakerLabel"] == "Shared microphone"


def test_removing_confirmed_participant_restores_anonymous_label(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "remove-link",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Hi",
                "speakerLabel": "Speaker 2",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    store.assign_speaker_participant(
        meeting["id"],
        speaker["id"],
        {"name": "Márta", "address": "marta@example.com"},
        source="llm",
    )
    removed = store.assign_speaker_participant(meeting["id"], speaker["id"], None, source="manual")
    assert removed["confirmedAttendee"] is None
    assert store.detail(meeting["id"])["segments"][0]["speakerLabel"] == "Speaker 2"


def test_meeting_local_speaker_name_does_not_rename_voice_profile(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "custom-name",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Hello",
                "speakerLabel": "Speaker 3",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    registered = store.register_speaker_embedding(meeting["id"], speaker["id"], "custom-name", [1.0] + [0.0] * 255)
    store.rename_speaker_profile(registered["profileId"], "Ada Lovelace")

    assignment = store.assign_speaker_display_name(meeting["id"], speaker["id"], "  Product   team  ")

    assert assignment["customDisplayName"] == "Product team"
    assert assignment["confirmedAttendee"] is None
    detail = store.detail(meeting["id"])
    assert detail["speakers"][0]["displayName"] == "Product team"
    assert detail["speakers"][0]["participantLinkSource"] == "custom_name"
    assert detail["speakers"][0]["confirmedAttendee"] is None
    assert detail["segments"][0]["speakerLabel"] == "Product team"
    profile = next(item for item in store.speaker_profiles() if item["id"] == registered["profileId"])
    assert profile["displayName"] == "Ada Lovelace"


def test_meeting_speaker_rename_does_not_mutate_a_saved_profile_after_voice_opt_out(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "opted-out-meeting-rename",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Hello",
                "speakerLabel": "Speaker 3",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    registered = store.register_speaker_embedding(
        meeting["id"],
        speaker["id"],
        "opted-out-meeting-rename",
        [1.0] + [0.0] * 255,
    )
    store.rename_speaker_profile(registered["profileId"], "Ada Lovelace")
    store.set_speaker_library_enabled(False)

    assert store.rename_speaker(meeting["id"], speaker["id"], "Meeting alias") == 1

    detail = store.detail(meeting["id"])
    assert detail["speakers"][0]["displayName"] == "Meeting alias"
    assert detail["segments"][0]["speakerLabel"] == "Meeting alias"
    profile = next(item for item in store.speaker_profiles() if item["id"] == registered["profileId"])
    assert profile["displayName"] == "Ada Lovelace"
    assert profile["isNamed"] is True


def test_audio_retention_removes_only_audio_records(store: MeetingStore):
    meeting = store.create(create_request(audio_retention_days=1))
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "keep-segment",
                "revision": "canonical",
                "source": "mixed",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1000,
                "text": "Keep this transcript.",
            }
        ],
    )
    store.add_audio_chunk(
        meeting["id"],
        source="system",
        sequence=0,
        relative_path="old.wav",
        started_at_ms=0,
        ended_at_ms=1000,
    )
    store.transition(meeting["id"], "capture_failed")
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    with database._get_connection() as conn:
        conn.execute("UPDATE meetings SET ended_at=? WHERE id=?", (old, meeting["id"]))
        conn.commit()
    assert store.expired_audio_meetings() == [meeting["id"]]
    store.mark_audio_purged(meeting["id"], purged_at=datetime.now(UTC).isoformat())
    detail = store.detail(meeting["id"])
    assert detail["segments"][0]["text"] == "Keep this transcript."
    assert store.audio_chunks(meeting["id"]) == []
    assert detail["captureMetadata"]["audioPurgedAt"]


def test_analysis_regeneration_keeps_immutable_superseded_version(store: MeetingStore):
    meeting = store.create(create_request())
    first = store.save_output(meeting["id"], kind="analysis", payload={"title": "First"})
    second = store.save_output(meeting["id"], kind="analysis", payload={"title": "Second"})

    detail = store.detail(meeting["id"])
    assert first["version"] == 1
    assert second["version"] == 2
    assert detail["outputs"][0]["payload"] == {"title": "Second"}
    assert detail["outputs"][0]["supersedesId"] == detail["outputVersions"][0]["id"]
    assert detail["outputVersions"][0]["payload"] == {"title": "First"}


def test_delivery_persists_idempotency_and_attempt_metadata(store: MeetingStore):
    meeting = store.create(create_request())
    delivery = claim_delivery(
        store,
        meeting["id"],
        target="https://example.com/hook",
        request_payload={"previewHash": "abc"},
    )
    assert delivery["status"] == "sending"
    assert delivery["idempotencyKey"]
    completed = store.update_delivery(
        delivery["id"],
        status="delivered",
        response_payload={"httpStatus": 204},
        attempt_count=2,
    )
    assert completed["payloadVersion"] == 1
    assert completed["attemptCount"] == 2


def test_voice_profiles_can_be_split_and_merged_without_losing_observations(store: MeetingStore):
    first = store.create(create_request())
    store.add_segments(
        first["id"],
        [
            {
                "id": "voice-first",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 1",
                "startMs": 0,
                "endMs": 3000,
                "text": "First sample",
            }
        ],
    )
    first_speaker = store.detail(first["id"])["speakers"][0]
    vector_a = [1.0] + [0.0] * 255
    initial = store.register_speaker_embedding(first["id"], first_speaker["id"], "voice-first", vector_a)
    store.rename_speaker_profile(initial["profileId"], "Alice")
    store.add_segments(
        first["id"],
        [
            {
                "id": "voice-first-confirmation",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "speakerLabel": "Remote 1",
                "startMs": 3200,
                "endMs": 6000,
                "text": "Second independent sample",
            }
        ],
    )
    store.register_speaker_embedding(first["id"], first_speaker["id"], "voice-first-confirmation", vector_a)
    auto_named = store.detail(first["id"])
    assert auto_named["speakers"][0]["displayName"] == "Alice"
    assert {segment["speakerLabel"] for segment in auto_named["segments"]} == {"Alice"}

    split = store.split_speaker_profile(first["id"], first_speaker["id"])
    assert split["oldProfileId"] == initial["profileId"]
    assert split["newProfileId"] != initial["profileId"]
    separated = store.detail(first["id"])
    assert separated["speakers"][0]["profileId"] == split["newProfileId"]
    assert separated["speakers"][0]["displayName"] == "Remote 1"
    assert {segment["speakerLabel"] for segment in separated["segments"]} == {"Remote 1"}
    store.transition(first["id"], "capture_failed")

    second = store.create(create_request())
    store.add_segments(
        second["id"],
        [
            {
                "id": "voice-second",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 2",
                "startMs": 0,
                "endMs": 3000,
                "text": "Second sample",
            }
        ],
    )
    second_speaker = store.detail(second["id"])["speakers"][0]
    vector_b = [0.0, 1.0] + [0.0] * 254
    other = store.register_speaker_embedding(second["id"], second_speaker["id"], "voice-second", vector_b)

    merged = store.merge_speaker_profiles(split["newProfileId"], other["profileId"])
    assert merged["targetProfileId"] == split["newProfileId"]
    profiles = {item["id"]: item for item in store.speaker_profiles()}
    assert other["profileId"] not in profiles
    assert profiles[split["newProfileId"]]["sampleCount"] == 3
    assert store.detail(second["id"])["speakers"][0]["profileId"] == split["newProfileId"]


def test_voice_profile_can_be_named_and_updates_confident_linked_speakers(store: MeetingStore):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "named-voice",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 1",
                "startMs": 0,
                "endMs": 3000,
                "text": "Hello",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    registered = store.register_speaker_embedding(meeting["id"], speaker["id"], "named-voice", [1.0] + [0.0] * 255)

    renamed = store.rename_speaker_profile(registered["profileId"], "  Ada   Lovelace  ")

    assert renamed["displayName"] == "Ada Lovelace"
    profile = next(item for item in store.speaker_profiles() if item["id"] == registered["profileId"])
    assert profile["isNamed"] is True
    assert profile["displayName"] == "Ada Lovelace"
    detail = store.detail(meeting["id"])
    assert detail["speakers"][0]["displayName"] == "Ada Lovelace"
    assert detail["segments"][0]["speakerLabel"] == "Ada Lovelace"


def test_voice_reprocess_creates_neutral_microphone_speaker_and_safe_preselection(
    store: MeetingStore,
):
    vector = [1.0] + [0.0] * 255
    enrolled = store.enroll_speaker_profile("Alexander Immler", vector)
    meeting = store.create(create_request(title="Historical local microphone"))
    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "unlabeled-microphone",
                "revision": "canonical",
                "source": "microphone",
                "sequence": 0,
                "startMs": 0,
                "endMs": 4_000,
                "text": "Canonical text stays unchanged.",
            }
        ],
    )
    virtual_speaker_id = hashlib.sha256(f"{meeting['id']}\0canonical\0microphone\0you".encode()).hexdigest()[:32]

    result = store.rematch_speaker_embeddings(
        meeting["id"],
        [
            {
                "speakerId": virtual_speaker_id,
                "speakerLabel": "You",
                "segmentId": "unlabeled-microphone",
                "source": "microphone",
                "embedding": vector,
                "quality": 1.0,
            }
        ],
    )

    assert result["processedSpeakerCount"] == 1
    detail = store.detail(meeting["id"])
    assert detail["segments"][0]["speakerId"] == virtual_speaker_id
    assert detail["segments"][0]["speakerLabel"] == "You"
    assert detail["segments"][0]["text"] == "Canonical text stays unchanged."
    speaker = detail["speakers"][0]
    assert speaker["profileId"] == enrolled["id"]
    assert speaker["displayName"] == "You"
    assert speaker["voiceMatch"] == {
        "profileId": enrolled["id"],
        "displayName": "Alexander Immler",
        "confidence": pytest.approx(1.0),
        "evidenceCount": 1,
        "matchState": "suggested",
        "canPreselect": True,
        "requiresConfirmation": True,
    }


def test_voice_reprocess_ignores_its_own_old_evidence_without_listing_the_segments(store: MeetingStore):
    def vector(angle: float) -> list[float]:
        return [math.cos(angle), math.sin(angle)] + [0.0] * 254

    meetings = []
    for name in ("earlier", "current"):
        meeting = store.create(create_request(title=name))
        segments = store.replace_segments(
            meeting["id"],
            "canonical",
            [
                {
                    "id": f"{name}-{index}",
                    "source": "system",
                    "speakerLabel": "Remote",
                    "startMs": index * 3_000,
                    "endMs": index * 3_000 + 2_500,
                    "text": "Sample",
                }
                for index in range(50)
            ],
        )
        meetings.append((meeting["id"], segments[0]["speakerId"]))
        store.transition(meeting["id"], "finalizing")
        store.transition(meeting["id"], "ready")
    (earlier_id, earlier_speaker), (current_id, current_speaker) = meetings
    learned = store.register_speaker_embedding(earlier_id, earlier_speaker, "earlier-0", vector(0.0))
    for index in range(2):
        old = store.register_speaker_embedding(current_id, current_speaker, f"current-{index}", vector(0.4))
        assert old["profileId"] == learned["profileId"]
    conn = database._get_connection()
    with conn:
        # The segment of an old observation can already be gone.
        conn.execute("UPDATE speaker_profile_observations SET segment_id=NULL WHERE segment_id='current-1'")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        result = store.rematch_speaker_embeddings(
            current_id,
            [{"speakerId": current_speaker, "segmentId": "current-2", "source": "system", "embedding": vector(0.3)}],
        )
    finally:
        conn.set_trace_callback(None)

    # Only the earlier meeting counts, not this meeting's previous evidence.
    match = result["speakers"][0]["voiceMatch"]
    assert match["profileId"] == learned["profileId"]
    assert match["confidence"] == pytest.approx(math.cos(0.3))
    assert store.speaker_profiles()[0]["sampleCount"] == 3
    reads = [sql for sql in statements if sql.startswith("SELECT") and "FROM speaker_profile_observations" in sql]
    assert reads
    assert not [sql for sql in reads if "current-" in sql]


def test_voice_reprocess_rolls_back_virtual_speaker_when_segment_changed(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "actual-segment",
                "source": "microphone",
                "startMs": 0,
                "endMs": 3_000,
                "text": "Keep me untouched",
            }
        ],
    )
    virtual_speaker_id = hashlib.sha256(f"{meeting['id']}\0canonical\0microphone\0you".encode()).hexdigest()[:32]

    with pytest.raises(ValueError, match="changed"):
        store.rematch_speaker_embeddings(
            meeting["id"],
            [
                {
                    "speakerId": virtual_speaker_id,
                    "speakerLabel": "You",
                    "segmentId": "missing-segment",
                    "source": "microphone",
                    "embedding": [1.0] + [0.0] * 255,
                }
            ],
        )

    detail = store.detail(meeting["id"])
    assert detail["speakers"] == []
    assert detail["segments"][0]["speakerId"] is None
    assert detail["segments"][0]["speakerLabel"] == ""
    assert detail["segments"][0]["text"] == "Keep me untouched"


def test_learned_voice_preview_candidate_is_bounded_and_never_exposes_a_path(
    store: MeetingStore,
):
    meeting = store.create(create_request())
    segment = store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "preview-segment",
                "source": "system",
                "speakerLabel": "Remote",
                "startMs": 1_000,
                "endMs": 21_000,
                "text": "A long enough sample",
            }
        ],
    )[0]
    learned = store.register_speaker_embedding(
        meeting["id"],
        segment["speakerId"],
        segment["id"],
        [1.0] + [0.0] * 255,
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    with database._get_connection() as conn:
        conn.execute(
            """INSERT INTO meeting_audio_assets
               (id,meeting_id,kind,relative_path,codec,sample_rate,channels,
                duration_ms,byte_size,sha256,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "preview-asset",
                meeting["id"],
                "playback_system",
                f"{meeting['id']}/final/system.opus",
                "opus",
                16_000,
                1,
                21_000,
                128,
                "a" * 64,
                "2026-07-15T10:00:00Z",
            ),
        )
        conn.commit()

    assert store.speaker_profile_preview_candidates(["another-profile"]) == {}
    candidate = store.speaker_profile_preview_candidates([learned["profileId"]])[learned["profileId"]]

    assert candidate == {
        "profileId": learned["profileId"],
        "meetingId": meeting["id"],
        "source": "system",
        "startMs": 9_000,
        "endMs": 13_000,
        "durationMs": 4_000,
    }
    assert not any("path" in key.casefold() for key in candidate)


def test_explicit_voice_enrollment_creates_named_privacy_minimal_profile(
    store: MeetingStore,
):
    profile = store.enroll_speaker_profile("  Ada   Lovelace  ", [1.0] + [0.0] * 255, quality=0.9)

    assert profile["displayName"] == "Ada Lovelace"
    assert profile["isNamed"] is True
    assert profile["enrolled"] is True
    assert profile["enrollmentSampleCount"] == 1
    assert profile["sampleCount"] == 1
    assert profile["enrolledAt"]
    forbidden = ("embedding", "audio", "path", "checksum")
    assert not any(term in key.lower() for key in profile for term in forbidden)
    public_profile = store.speaker_profiles()[0]
    assert public_profile == profile

    with database._get_connection() as conn:
        stored = conn.execute(
            """SELECT enrollment_embedding_blob,enrollment_sample_count
               FROM speaker_profiles WHERE id=?""",
            (profile["id"],),
        ).fetchone()
    assert len(stored["enrollment_embedding_blob"]) == 1_024
    assert stored["enrollment_sample_count"] == 1


def test_speaker_profile_keeps_one_private_playable_reference_clip(store: MeetingStore):
    pcm = struct.pack(
        "<96000h",
        *[round(4_000 * math.sin(2 * math.pi * 190 * index / 16_000)) for index in range(96_000)],
    )
    audio, duration_ms = voice_reference_wav(pcm, sample_rate=16_000)

    profile = store.enroll_speaker_profile(
        "Ada Lovelace",
        [1.0] + [0.0] * 255,
        preview_audio=audio,
        preview_duration_ms=duration_ms,
        preview_source="enrollment",
    )

    assert not any("audio" in key.casefold() for key in profile)
    assert store.speaker_profile_previews() == {
        profile["id"]: {
            "profileId": profile["id"],
            "durationMs": 4_000,
            "source": "enrollment",
            "createdAt": profile["createdAt"],
            "updatedAt": profile["updatedAt"],
        }
    }
    stored = store.speaker_profile_preview(profile["id"])
    assert stored is not None
    assert stored["audio"] == audio
    assert stored["mimeType"] == "audio/wav"
    with wave.open(io.BytesIO(stored["audio"]), "rb") as reader:
        assert reader.getnframes() == 64_000

    assert store.delete_speaker_profile(profile["id"]) is True
    assert store.speaker_profile_preview(profile["id"]) is None


def test_disabled_voice_library_cannot_backfill_a_speaker_preview(store: MeetingStore):
    profile = store.enroll_speaker_profile("Ada Lovelace", [1.0] + [0.0] * 255)
    audio, duration_ms = voice_reference_wav(
        b"\0\0" * (4 * 16_000),
        sample_rate=16_000,
    )
    store.set_speaker_library_enabled(False)

    with pytest.raises(VoiceLibraryDisabled, match="Voice Library is turned off"):
        store.save_speaker_profile_preview(
            profile["id"],
            audio,
            duration_ms=duration_ms,
            source="system",
        )

    assert store.speaker_profile_preview(profile["id"]) is None


def test_profile_merge_preserves_target_reference_and_deletes_source_reference(store: MeetingStore):
    audio, duration_ms = voice_reference_wav(b"\0\0" * (4 * 16_000), sample_rate=16_000)
    target = store.enroll_speaker_profile(
        "Alice",
        [1.0] + [0.0] * 255,
        preview_audio=audio,
        preview_duration_ms=duration_ms,
    )
    source_audio = audio[:-2] + b"\1\0"
    source = store.enroll_speaker_profile(
        "Alicia",
        [0.0, 1.0] + [0.0] * 254,
        preview_audio=source_audio,
        preview_duration_ms=duration_ms,
    )

    store.merge_speaker_profiles(target["id"], source["id"])

    assert store.speaker_profile_preview(target["id"])["audio"] == audio
    assert store.speaker_profile_preview(source["id"]) is None


def test_existing_voice_profiles_migrate_to_enrollment_schema_without_data_loss(monkeypatch, tmp_path):
    database._close_all_connections()
    target = tmp_path / "legacy-voice-library.db"
    monkeypatch.setattr(database, "_DB_PATH", target)
    with sqlite3.connect(target) as conn:
        conn.executescript(
            """
            CREATE TABLE speaker_profiles (
                id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                embedding_json TEXT NOT NULL DEFAULT '[]',
                embedding_blob BLOB,
                is_named INTEGER NOT NULL DEFAULT 0,
                sample_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO speaker_profiles (
                id,display_name,is_named,sample_count,created_at,updated_at
            ) VALUES (
                'legacy-profile','Legacy Alice',1,2,
                '2026-07-01T10:00:00+00:00','2026-07-01T11:00:00+00:00'
            );
            """
        )

    migrated_store = MeetingStore()
    migrated_store.initialize()

    profile = migrated_store.speaker_profiles()[0]
    assert profile["id"] == "legacy-profile"
    assert profile["displayName"] == "Legacy Alice"
    assert profile["sampleCount"] == 2
    assert profile["enrolled"] is False
    assert profile["enrollmentSampleCount"] == 0
    assert profile["enrolledAt"] == ""
    with database._get_connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(speaker_profiles)")}
    assert {
        "enrollment_embedding_blob",
        "enrollment_sample_count",
        "enrollment_weight_sum",
        "enrollment_resultant_norm",
        "enrolled_at",
    }.issubset(columns)
    with database._get_connection() as conn:
        preview_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='speaker_profile_previews'"
        ).fetchone()
    assert preview_table is not None
    database._close_all_connections()


def test_enrollment_seed_matches_meeting_voice_and_survives_meeting_deletion(
    store: MeetingStore,
):
    vector = [1.0] + [0.0] * 255
    profile = store.enroll_speaker_profile("Alice", vector)
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "enrolled-a",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 1",
                "startMs": 0,
                "endMs": 3_000,
                "text": "First enrolled sample",
            },
            {
                "id": "enrolled-b",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "speakerLabel": "Remote 1",
                "startMs": 3_000,
                "endMs": 6_000,
                "text": "Second enrolled sample",
            },
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]

    first = store.register_speaker_embedding(meeting["id"], speaker["id"], "enrolled-a", vector)
    second = store.register_speaker_embedding(meeting["id"], speaker["id"], "enrolled-b", vector)

    assert first["profileId"] == profile["id"]
    assert first["matched"] is True
    assert first["autoNamed"] is False
    assert second["profileId"] == profile["id"]
    assert second["autoNamed"] is True
    assert store.detail(meeting["id"])["speakers"][0]["displayName"] == "Alice"
    assert store.speaker_profiles()[0]["sampleCount"] == 3

    assert store.delete(meeting["id"]) is True
    preserved = store.speaker_profiles()
    assert len(preserved) == 1
    assert preserved[0]["id"] == profile["id"]
    assert preserved[0]["enrolled"] is True
    assert preserved[0]["enrollmentSampleCount"] == 1
    assert preserved[0]["sampleCount"] == 1


def test_voice_profile_merge_combines_enrollment_seeds_without_exposing_them(
    store: MeetingStore,
):
    target = store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255)
    target = store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255, profile_id=target["id"])
    source = store.enroll_speaker_profile("Alicia", [0.0, 1.0] + [0.0] * 254)

    result = store.merge_speaker_profiles(target["id"], source["id"])

    assert result == {
        "targetProfileId": target["id"],
        "mergedProfileId": source["id"],
    }
    profiles = store.speaker_profiles()
    assert len(profiles) == 1
    merged = profiles[0]
    assert merged["id"] == target["id"]
    assert merged["enrollmentSampleCount"] == 3
    assert merged["sampleCount"] == 3
    assert merged["enrolled"] is True
    assert not any("embedding" in key.lower() for key in merged)

    with database._get_connection() as conn:
        row = conn.execute("SELECT embedding_blob FROM speaker_profiles WHERE id=?", (target["id"],)).fetchone()
    centroid = store._embedding_values(row["embedding_blob"])
    assert centroid is not None
    assert centroid[0] == pytest.approx(2 / 5**0.5)
    assert centroid[1] == pytest.approx(1 / 5**0.5)


def test_voice_profile_merge_updates_automatic_names_in_existing_meeting(
    store: MeetingStore,
):
    target_vector = [1.0] + [0.0] * 255
    source_vector = [0.0, 1.0] + [0.0] * 254
    target = store.enroll_speaker_profile("Alice", target_vector)
    source = store.enroll_speaker_profile("Alicia", source_vector)
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "merge-target",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "First",
                "speakerLabel": "Remote 1",
            },
            {
                "id": "merge-source",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "startMs": 1_000,
                "endMs": 2_000,
                "text": "Second",
                "speakerLabel": "Remote 2",
            },
            {
                "id": "merge-target-confirm",
                "revision": "canonical",
                "source": "system",
                "sequence": 2,
                "startMs": 2_000,
                "endMs": 3_000,
                "text": "First again",
                "speakerLabel": "Remote 1",
            },
            {
                "id": "merge-source-confirm",
                "revision": "canonical",
                "source": "system",
                "sequence": 3,
                "startMs": 3_000,
                "endMs": 4_000,
                "text": "Second again",
                "speakerLabel": "Remote 2",
            },
            {
                "id": "merge-custom",
                "revision": "canonical",
                "source": "system",
                "sequence": 4,
                "startMs": 4_000,
                "endMs": 5_000,
                "text": "Third",
                "speakerLabel": "Remote 3",
            },
            {
                "id": "merge-custom-confirm",
                "revision": "canonical",
                "source": "system",
                "sequence": 5,
                "startMs": 5_000,
                "endMs": 6_000,
                "text": "Third again",
                "speakerLabel": "Remote 3",
            },
            {
                "id": "merge-target-custom",
                "revision": "canonical",
                "source": "system",
                "sequence": 6,
                "startMs": 6_000,
                "endMs": 7_000,
                "text": "Fourth",
                "speakerLabel": "Remote 4",
            },
            {
                "id": "merge-target-custom-confirm",
                "revision": "canonical",
                "source": "system",
                "sequence": 7,
                "startMs": 7_000,
                "endMs": 8_000,
                "text": "Fourth again",
                "speakerLabel": "Remote 4",
            },
        ],
    )
    speakers = {item["label"]: item for item in store.detail(meeting["id"])["speakers"]}
    store.register_speaker_embedding(meeting["id"], speakers["Remote 1"]["id"], "merge-target", target_vector)
    store.register_speaker_embedding(meeting["id"], speakers["Remote 1"]["id"], "merge-target-confirm", target_vector)
    store.register_speaker_embedding(meeting["id"], speakers["Remote 2"]["id"], "merge-source", source_vector)
    store.register_speaker_embedding(meeting["id"], speakers["Remote 2"]["id"], "merge-source-confirm", source_vector)
    store.register_speaker_embedding(meeting["id"], speakers["Remote 3"]["id"], "merge-custom", source_vector)
    store.register_speaker_embedding(meeting["id"], speakers["Remote 3"]["id"], "merge-custom-confirm", source_vector)
    store.assign_speaker_display_name(meeting["id"], speakers["Remote 3"]["id"], "Board room")
    store.register_speaker_embedding(meeting["id"], speakers["Remote 4"]["id"], "merge-target-custom", target_vector)
    store.register_speaker_embedding(
        meeting["id"],
        speakers["Remote 4"]["id"],
        "merge-target-custom-confirm",
        target_vector,
    )
    store.assign_speaker_display_name(meeting["id"], speakers["Remote 4"]["id"], "Moderator desk")

    store.merge_speaker_profiles(target["id"], source["id"])

    detail = store.detail(meeting["id"])
    assert {speaker["profileId"] for speaker in detail["speakers"]} == {target["id"]}
    assert {speaker["displayName"] for speaker in detail["speakers"]} == {
        "Alice",
        "Board room",
        "Moderator desk",
    }
    labels_by_speaker = {speaker["label"]: speaker["displayName"] for speaker in detail["speakers"]}
    assert labels_by_speaker == {
        "Remote 1": "Alice",
        "Remote 2": "Alice",
        "Remote 3": "Board room",
        "Remote 4": "Moderator desk",
    }
    original_label_by_id = {speaker["id"]: speaker["label"] for speaker in detail["speakers"]}
    segment_labels_by_speaker: dict[str, set[str]] = {}
    for segment in detail["segments"]:
        original_label = original_label_by_id[segment["speakerId"]]
        segment_labels_by_speaker.setdefault(original_label, set()).add(segment["speakerLabel"])
    assert segment_labels_by_speaker == {
        "Remote 1": {"Alice"},
        "Remote 2": {"Alice"},
        "Remote 3": {"Board room"},
        "Remote 4": {"Moderator desk"},
    }


@pytest.mark.parametrize("named_requested_as_target", [True, False])
def test_voice_profile_merge_preserves_only_named_profile_in_both_directions(
    store: MeetingStore,
    named_requested_as_target: bool,
):
    named_vector = [1.0] + [0.0] * 255
    unnamed_vector = [0.0, 1.0] + [0.0] * 254
    named = store.enroll_speaker_profile("Alice", named_vector)
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "canonical-named",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "startMs": 0,
                "endMs": 1_000,
                "text": "Named",
                "speakerLabel": "Remote named",
            },
            {
                "id": "canonical-unnamed",
                "revision": "canonical",
                "source": "system",
                "sequence": 1,
                "startMs": 1_000,
                "endMs": 2_000,
                "text": "Unnamed",
                "speakerLabel": "Remote unnamed",
            },
        ],
    )
    speakers = {item["label"]: item for item in store.detail(meeting["id"])["speakers"]}
    named_match = store.register_speaker_embedding(
        meeting["id"],
        speakers["Remote named"]["id"],
        "canonical-named",
        named_vector,
    )
    unnamed_match = store.register_speaker_embedding(
        meeting["id"],
        speakers["Remote unnamed"]["id"],
        "canonical-unnamed",
        unnamed_vector,
    )
    assert named_match["profileId"] == named["id"]
    assert unnamed_match["profileId"] != named["id"]

    requested_target, requested_source = (
        (named["id"], unnamed_match["profileId"])
        if named_requested_as_target
        else (unnamed_match["profileId"], named["id"])
    )
    result = store.merge_speaker_profiles(requested_target, requested_source)

    assert result == {
        "targetProfileId": named["id"],
        "mergedProfileId": unnamed_match["profileId"],
    }
    profiles = store.speaker_profiles()
    assert [(item["id"], item["displayName"], item["isNamed"]) for item in profiles] == [
        (named["id"], "Alice", True),
    ]
    detail = store.detail(meeting["id"])
    assert {speaker["profileId"] for speaker in detail["speakers"]} == {named["id"]}
    # Both rows had only one observation, so both were anonymous before the
    # explicit merge. The named target must project onto both afterwards.
    assert {speaker["displayName"] for speaker in detail["speakers"]} == {"Alice"}
    assert {segment["speakerLabel"] for segment in detail["segments"]} == {"Alice"}


def test_voice_profile_split_keeps_explicit_seed_only_on_original_profile(
    store: MeetingStore,
):
    vector = [1.0] + [0.0] * 255
    enrolled = store.enroll_speaker_profile("Alice", vector)
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "split-enrolled",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 1",
                "startMs": 0,
                "endMs": 3_000,
                "text": "This voice belongs elsewhere",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    linked = store.register_speaker_embedding(meeting["id"], speaker["id"], "split-enrolled", vector)
    assert linked["profileId"] == enrolled["id"]

    split = store.split_speaker_profile(meeting["id"], speaker["id"])
    profiles = {profile["id"]: profile for profile in store.speaker_profiles()}

    original = profiles[split["oldProfileId"]]
    separated = profiles[split["newProfileId"]]
    assert original["enrolled"] is True
    assert original["enrollmentSampleCount"] == 1
    assert original["sampleCount"] == 1
    assert separated["enrolled"] is False
    assert separated["enrollmentSampleCount"] == 0
    assert separated["sampleCount"] == 1


def test_voice_enrollment_centroid_is_order_independent_and_quality_weighted(
    store: MeetingStore,
):
    axis_a = [1.0] + [0.0] * 255
    axis_b = [0.0, 1.0] + [0.0] * 254

    first = store.enroll_speaker_profile("First", axis_a)
    store.enroll_speaker_profile("First", axis_b, profile_id=first["id"])
    store.enroll_speaker_profile("First", axis_b, profile_id=first["id"])

    second = store.enroll_speaker_profile("Second", axis_b)
    store.enroll_speaker_profile("Second", axis_a, profile_id=second["id"])
    store.enroll_speaker_profile("Second", axis_b, profile_id=second["id"])

    weighted = store.enroll_speaker_profile("Weighted", axis_a, quality=1.0)
    store.enroll_speaker_profile("Weighted", axis_b, quality=0.35, profile_id=weighted["id"])

    with database._get_connection() as conn:
        rows = {
            row["id"]: store._embedding_values(row["embedding_blob"])
            for row in conn.execute("SELECT id,embedding_blob FROM speaker_profiles").fetchall()
        }

    expected = [1 / 5**0.5, 2 / 5**0.5] + [0.0] * 254
    assert rows[first["id"]] == pytest.approx(expected)
    assert rows[second["id"]] == pytest.approx(expected)
    weighted_norm = (1.0 + 0.35**2) ** 0.5
    assert rows[weighted["id"]][0] == pytest.approx(1.0 / weighted_norm)
    assert rows[weighted["id"]][1] == pytest.approx(0.35 / weighted_norm)


def test_voice_profile_sample_count_includes_observations_beyond_matching_window(
    store: MeetingStore,
):
    profile = store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255)
    meeting = store.create(create_request())
    blob = store._embedding_blob([1.0] + [0.0] * 255)
    now = "2026-07-13T10:00:00+00:00"

    with database._get_connection() as conn:
        for index in range(25):
            conn.execute(
                """INSERT INTO speaker_profile_observations
                   (id,profile_id,meeting_id,segment_id,similarity,
                    embedding_blob,quality,created_at)
                   VALUES (?,?,?,NULL,?,?,?,?)""",
                (
                    f"observation-{index}",
                    profile["id"],
                    meeting["id"],
                    0.95,
                    blob,
                    0.9,
                    now,
                ),
            )
        store._recompute_speaker_profile_conn(conn, profile["id"], now)
        conn.commit()

    assert store.speaker_profiles()[0]["sampleCount"] == 26


def test_deleted_voice_library_blocks_late_finalizer_registration_until_reenabled(
    store: MeetingStore,
):
    preview_audio, preview_duration_ms = voice_reference_wav(
        b"\0\0" * (4 * 16_000),
        sample_rate=16_000,
    )
    existing = store.enroll_speaker_profile(
        "Existing voice",
        [0.0, 1.0] + [0.0] * 254,
        preview_audio=preview_audio,
        preview_duration_ms=preview_duration_ms,
    )
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "late-finalizer-segment",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 1",
                "startMs": 0,
                "endMs": 3_000,
                "text": "Late finalizer sample",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    linked = store.register_speaker_embedding(
        meeting["id"],
        speaker["id"],
        "late-finalizer-segment",
        [1.0] + [0.0] * 255,
    )
    assert linked["profileId"]
    store.delete_all_speaker_profiles()
    assert store.speaker_profile_preview(existing["id"]) is None
    with pytest.raises(VoiceLibraryDisabled, match="Voice Library is turned off"):
        store.split_speaker_profile(meeting["id"], speaker["id"])

    skipped = store.register_speaker_embedding(
        meeting["id"],
        speaker["id"],
        "late-finalizer-segment",
        [1.0] + [0.0] * 255,
    )

    assert skipped["skipped"] == "voice_library_disabled"
    assert store.speaker_profiles() == []
    with pytest.raises(VoiceLibraryDisabled, match="Voice Library is turned off"):
        store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255)

    store.set_speaker_library_enabled(True)
    profile = store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255)
    assert profile["displayName"] == "Alice"


def test_cross_process_voice_library_opt_out_wins_against_a_merge_before_its_write(
    store: MeetingStore,
    monkeypatch,
):
    target = store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255)
    source = store.enroll_speaker_profile("Alicia", [0.0, 1.0] + [0.0] * 254)
    merge_before_write = Event()
    allow_merge_write = Event()
    original_get_connection = database._get_connection

    class PausingConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, sql, parameters=()):
            normalized = " ".join(str(sql).upper().split())
            # Old code reaches the profile UPDATE after stale reads. The fixed
            # path pauses before taking the BEGIN IMMEDIATE writer lock.
            if not merge_before_write.is_set() and (
                normalized == "BEGIN IMMEDIATE"
                or normalized.startswith("UPDATE SPEAKER_PROFILES SET ENROLLMENT_EMBEDDING_BLOB")
            ):
                merge_before_write.set()
                if not allow_merge_write.wait(timeout=3):
                    raise TimeoutError("merge write was not released")
            return self._connection.execute(sql, parameters)

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, *args):
            return self._connection.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def get_connection():
        connection = original_get_connection()
        if current_thread().name.startswith("voice-merge"):
            return PausingConnection(connection)
        return connection

    monkeypatch.setattr(database, "_get_connection", get_connection)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-merge") as executor:
        future = executor.submit(store.merge_speaker_profiles, target["id"], source["id"])
        try:
            assert merge_before_write.wait(timeout=15.0)
            other_process = MeetingStore()
            other_process.set_speaker_library_enabled(False)
        finally:
            allow_merge_write.set()

        with pytest.raises(VoiceLibraryDisabled, match="Voice Library is turned off"):
            future.result(timeout=3)

    assert store.speaker_library_enabled() is False
    assert {profile["id"] for profile in store.speaker_profiles()} == {target["id"], source["id"]}


def test_cross_process_voice_library_opt_out_wins_against_a_rename_before_its_write(
    store: MeetingStore,
    monkeypatch,
):
    profile = store.enroll_speaker_profile("Alice", [1.0] + [0.0] * 255)
    rename_before_write = Event()
    allow_rename_write = Event()
    original_get_connection = database._get_connection

    class PausingConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, sql, parameters=()):
            normalized = " ".join(str(sql).upper().split())
            if not rename_before_write.is_set() and (
                normalized == "BEGIN IMMEDIATE" or normalized.startswith("UPDATE SPEAKER_PROFILES SET DISPLAY_NAME")
            ):
                rename_before_write.set()
                if not allow_rename_write.wait(timeout=3):
                    raise TimeoutError("rename write was not released")
            return self._connection.execute(sql, parameters)

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, *args):
            return self._connection.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def get_connection():
        connection = original_get_connection()
        if current_thread().name.startswith("voice-rename"):
            return PausingConnection(connection)
        return connection

    monkeypatch.setattr(database, "_get_connection", get_connection)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-rename") as executor:
        future = executor.submit(store.rename_speaker_profile, profile["id"], "Alicia")
        try:
            assert rename_before_write.wait(timeout=15.0)
            MeetingStore().set_speaker_library_enabled(False)
        finally:
            allow_rename_write.set()

        with pytest.raises(VoiceLibraryDisabled, match="Voice Library is turned off"):
            future.result(timeout=3)

    assert store.speaker_library_enabled() is False
    assert store.speaker_profiles()[0]["displayName"] == "Alice"


def test_whole_library_delete_wins_against_a_split_that_has_not_started_its_write(
    store: MeetingStore,
    monkeypatch,
):
    meeting = store.create(create_request())
    store.add_segments(
        meeting["id"],
        [
            {
                "id": "split-delete-race-segment",
                "revision": "canonical",
                "source": "system",
                "sequence": 0,
                "speakerLabel": "Remote 1",
                "startMs": 0,
                "endMs": 3_000,
                "text": "Race sample",
            }
        ],
    )
    speaker = store.detail(meeting["id"])["speakers"][0]
    store.register_speaker_embedding(
        meeting["id"],
        speaker["id"],
        "split-delete-race-segment",
        [1.0] + [0.0] * 255,
    )

    split_before_write = Event()
    allow_split_write = Event()
    original_get_connection = database._get_connection

    class PausingConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, sql, parameters=()):
            normalized = " ".join(str(sql).upper().split())
            # Old code pauses after stale reads but before INSERT. The fixed
            # path pauses before it obtains the BEGIN IMMEDIATE writer lock.
            if not split_before_write.is_set() and (
                normalized == "BEGIN IMMEDIATE" or normalized.startswith("INSERT INTO SPEAKER_PROFILES")
            ):
                split_before_write.set()
                if not allow_split_write.wait(timeout=3):
                    raise TimeoutError("split write was not released")
            return self._connection.execute(sql, parameters)

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, *args):
            return self._connection.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def get_connection():
        connection = original_get_connection()
        if current_thread().name.startswith("voice-split"):
            return PausingConnection(connection)
        return connection

    monkeypatch.setattr(database, "_get_connection", get_connection)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-split") as executor:
        future = executor.submit(
            store.split_speaker_profile,
            meeting["id"],
            speaker["id"],
        )
        try:
            assert split_before_write.wait(timeout=15.0)
            assert store.delete_all_speaker_profiles() == 1
        finally:
            allow_split_write.set()

        with pytest.raises(VoiceLibraryDisabled, match="Voice Library is turned off"):
            future.result(timeout=3)

    assert store.speaker_library_enabled() is False
    assert store.speaker_profiles() == []
    assert store.detail(meeting["id"])["speakers"][0]["profileId"] is None
