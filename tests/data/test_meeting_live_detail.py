"""Database work budgets for loading an active Meeting's live transcript."""

import pytest
from test_meeting_store import create_request, store as store

from src import database
from src.data.meeting_store import MeetingStore


@pytest.mark.parametrize("speaker_count,history", [(64, 0), (4, 4_800)])
def test_live_speakers_avoid_repeated_segment_and_profile_scans(store: MeetingStore, speaker_count, history):
    meeting_id = store.create(create_request())["id"]
    store.transition(meeting_id, "recording")
    conn = database._get_connection()
    if history:
        # A previous meeting can have many observations. Loading anonymous
        # speakers must not search them once per source or reconnect.
        with conn:
            conn.execute(
                "INSERT INTO speaker_profiles(id,display_name,created_at,updated_at) VALUES('sample','Test','now','now')"
            )
            conn.executemany(
                "INSERT INTO speaker_profile_observations(id,profile_id,meeting_id,created_at) VALUES(?,'sample',?,'now')",
                ((str(i), meeting_id) for i in range(history)),
            )
        for state in ("stopping", "finalizing", "ready"):
            store.transition(meeting_id, state)
        meeting_id = store.create(create_request())["id"]
        store.transition(meeting_id, "recording")
    store.add_segments(
        meeting_id,
        (
            {
                "source": "system",
                "startMs": i * 1_500,
                "endMs": i * 1_500 + 1_400,
                "speakerLabel": f"Speaker {i * speaker_count // 1_200}",
                "text": "Test",
            }
            for i in range(1_200)
        ),
    )
    steps = 0

    def count_steps():
        nonlocal steps
        steps += 100
        return 0

    conn.set_progress_handler(count_steps, 100)
    try:
        detail = store.detail(meeting_id)
    finally:
        conn.set_progress_handler(None, 0)
    assert len(detail["segments"]) == 1_200
    assert len(detail["speakers"]) == speaker_count
    assert {s["id"] for s in detail["speakers"]} == {segment["speakerId"] for segment in detail["segments"]}
    assert all(s["voiceMatch"] is None for s in detail["speakers"])
    assert steps < 80_000, f"{steps=}"


def test_live_detail_filters_speaker_ids_by_meeting_and_visible_revision(store: MeetingStore):
    previous = store.create(create_request())["id"]
    store.append_live_segment(
        previous, {"source": "system", "speakerId": "foreign", "speakerLabel": "Previous", "text": "Test"}
    )
    store.transition(previous, "capture_failed")
    current = store.create(create_request())["id"]
    speaker_id = 'Gruppe "Ä", 2'
    for key in ("foreign", speaker_id, None):
        store.append_live_segment(
            current, {"source": "system", "speakerId": key, "speakerLabel": "Group" if key else "", "text": "Test"}
        )
    # Before finalization, the default revision falls back to the live rows.
    fallback = store.detail(current)
    assert [row["id"] for row in fallback["speakers"]] == [speaker_id]
    store.replace_segments(
        current,
        "canonical",
        [{"source": "system", "speakerId": "canonical", "speakerLabel": "Group", "text": "Test"}],
    )
    assert [row["id"] for row in store.detail(current)["speakers"]] == ["canonical"]
    assert store.detail(current, revision="live")["speakers"] == fallback["speakers"]
