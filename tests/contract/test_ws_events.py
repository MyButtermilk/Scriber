import asyncio

import pytest

from src.core.ws_contracts import (
    WS_API_VERSION,
    WSContractError,
    audio_level_event,
    error_event,
    frontend_performance_flush_event,
    history_updated_event,
    input_warning_event,
    local_polishing_model_progress_event,
    meeting_audio_level_event,
    meeting_checkpoint_event,
    meeting_detected_event,
    meeting_import_progress_event,
    meeting_live_status_event,
    meeting_note_event,
    meeting_segment_event,
    meeting_state_event,
    meeting_transcript_edited_event,
    podcast_episode_ready_event,
    podcast_episodes_discovered_event,
    post_processing_fallback_used_event,
    session_finished_event,
    session_started_event,
    state_event,
    status_event,
    transcribing_event,
    transcript_event,
    validate_event_payload,
    version_event_payload,
)
from src.web_api import ScriberWebController


def test_meeting_event_builders_are_versioned_and_valid():
    payloads = [
        meeting_state_event({"id": "meeting-1", "state": "recording"}),
        meeting_segment_event(
            "meeting-1",
            {
                "id": "segment-1",
                "revision": "live",
                "source": "microphone",
                "speakerLabel": "You",
                "startMs": 100,
                "endMs": 850,
                "text": "Hello",
                "sequence": 0,
                "isFinal": True,
            },
        ),
        meeting_note_event("meeting-1", {"id": "note-1", "body": "Follow up"}),
        meeting_audio_level_event("meeting-1", "microphone", 0.25),
        meeting_checkpoint_event(
            "meeting-1",
            {
                "id": "checkpoint-1",
                "meetingId": "meeting-1",
                "sequence": 1,
                "cutoffMs": 30_000,
                "segmentCount": 3,
                "sources": ["microphone", "system"],
                "frontiers": {"logical": {"microphone": 30_000, "system": 30_000}},
                "commitOrdinal": 2,
                "snapshotSha256": "a" * 64,
                "createdAt": "2026-07-12T10:00:00+00:00",
                "updatedAt": "2026-07-12T10:00:00+00:00",
            },
        ),
        meeting_transcript_edited_event(
            "meeting-1",
            {
                "id": "segment-1",
                "meetingId": "meeting-1",
                "revision": "canonical",
                "source": "system",
                "startMs": 0,
                "endMs": 1_000,
                "durationMs": 1_000,
                "text": "Corrected",
                "sequence": 0,
                "speakerLabel": "Speaker 1",
                "isFinal": True,
            },
            transcript_edit_version=1,
            outputs_stale=True,
        ),
        meeting_live_status_event("meeting-1", "system", "reconnecting", 1),
        meeting_import_progress_event("import-1", "receiving", 0.5, "Uploading", received_bytes=50, expected_bytes=100),
        meeting_detected_event("detect-1", "Teams meeting", source="window"),
    ]
    for payload in payloads:
        validate_event_payload(payload)


def test_ws_event_builders_match_contract():
    payloads = [
        status_event("Listening", True, session_id="s1"),
        audio_level_event(0.12, session_id="s1"),
        input_warning_event(
            True,
            message="Mic level too low",
            code="mic_level_very_low",
            actions=[
                {
                    "id": "open_input_volume",
                    "label": "Open input volume",
                    "uri": "ms-settings:sound-defaultinputproperties",
                }
            ],
            session_id="s1",
        ),
        transcript_event("hello", True, session_id="s1"),
        transcript_event("next", True, session_id="s1", final_sequence=2),
        error_event("failed", session_id="s1"),
        error_event(
            "Soniox rejected the API key. Check the Soniox key in Settings.",
            title="Soniox API key issue",
            provider="soniox",
            provider_label="Soniox",
            category="auth_invalid",
            code="401",
            retryable=False,
            session_id="s1",
        ),
        history_updated_event(),
        history_updated_event(
            transcript_id="t1",
            transcript_type="youtube",
            status="processing",
            step="Transcribing...",
            summary_status="pending",
            updated_at="2026-06-09T12:00:00",
            reason="progress",
        ),
        post_processing_fallback_used_event(
            "post-processing-fallback:s1",
            "cerebras/gemma-4-31b",
            "minimax/minimax-m3",
            desktop_notification_accepted=True,
            reason="quota_exceeded",
            session_id="s1",
        ),
        frontend_performance_flush_event("webview-123", 4),
        transcribing_event(session_id="s1"),
        session_started_event({"id": "s1"}, session_id="s1"),
        session_finished_event({"id": "s1"}, session_id="s1"),
    ]
    for payload in payloads:
        assert payload["apiVersion"] == WS_API_VERSION
        validate_event_payload(payload)


def test_podcast_events_are_bounded_and_valid():
    podcasts = [{"subscriptionId": f"{index:032x}", "title": "  A\n podcast  " * 40, "count": 2} for index in range(7)]
    discovered = podcast_episodes_discovered_event("event-1", podcasts, queued_count=3)
    validate_event_payload(discovered)
    assert discovered["count"] == 14
    assert len(discovered["podcasts"]) == 5
    assert all(len(item["title"]) <= 300 and "\n" not in item["title"] for item in discovered["podcasts"])
    ready = podcast_episode_ready_event(
        "event-2",
        episode_id="a" * 32,
        subscription_id="b" * 32,
        transcript_id="c" * 32,
        title="Episode",
        podcast_title="Podcast",
    )
    validate_event_payload(ready)

    for invalid in (
        {**discovered, "podcasts": []},
        {**discovered, "count": -1},
        {**discovered, "queuedCount": True},
        {**discovered, "podcasts": [{"subscriptionId": "s", "title": "t", "count": 0}]},
        {**ready, "transcriptId": ""},
        {key: value for key, value in ready.items() if key != "title"},
    ):
        with pytest.raises(WSContractError):
            validate_event_payload(invalid)


@pytest.mark.parametrize(
    ("reason", "status", "expected_category"),
    [
        ("invalid_request_error", 401, "authentication"),
        ("quota_exceeded", 402, "quota_or_payment"),
        ("rate_limit_error", 429, "rate_limit"),
        ("server_error", 503, "provider_unavailable"),
        ("timeout", None, "timeout"),
        ("output_limit", None, "output_limit"),
        ("invalid_request_error", 400, "request_rejected"),
        ("provider_error", None, "provider_error"),
    ],
)
def test_post_processing_fallback_event_classifies_public_failure_reason(reason, status, expected_category):
    payload = post_processing_fallback_used_event(
        "post-processing-fallback:s1",
        "cerebras/gemma-4-31b",
        "minimax/minimax-m3",
        reason=reason,
        primary_failure_status=status,
    )

    assert payload["reasonCategory"] == expected_category
    if status is None:
        assert "primaryFailureStatus" not in payload
    else:
        assert payload["primaryFailureStatus"] == status
    validate_event_payload(payload)


def test_post_processing_fallback_event_drops_unbounded_provider_error_text():
    payload = post_processing_fallback_used_event(
        "post-processing-fallback:s1",
        "cerebras/gemma-4-31b",
        "minimax/minimax-m3",
        reason="synthetic upstream error body with request details",
        primary_failure_status=500,
    )

    assert "reason" not in payload
    assert payload["reasonCategory"] == "provider_unavailable"
    validate_event_payload(payload)


def test_ws_state_and_auxiliary_events_match_contract():
    payloads = [
        state_event(
            {
                "listening": False,
                "voiceEnrollmentActive": False,
                "status": "Stopped",
                "inputWarning": "",
                "inputWarningCode": "",
                "inputWarningActions": [],
                "current": None,
                "sessionId": None,
                "backgroundProcessing": False,
                "recordingState": "idle",
                "transcribing": False,
                "pendingPostProcessingFallback": post_processing_fallback_used_event(
                    "post-processing-fallback:replay-1",
                    "cerebras/gemma-4-31b",
                    "minimax/minimax-m3",
                    desktop_notification_accepted=False,
                ),
            }
        ),
        version_event_payload({"type": "settings_updated"}),
        version_event_payload({"type": "microphones_updated", "devices": [], "favoriteMicRestored": False}),
        version_event_payload(
            {
                "type": "onnx_download_progress",
                "modelId": "nemo-parakeet",
                "progress": 10.0,
                "status": "downloading",
                "message": "Downloading",
            }
        ),
        version_event_payload({"type": "onnx_models_updated", "modelId": "nemo-parakeet"}),
        local_polishing_model_progress_event(
            {
                "variant": "qad_q4_0",
                "status": "downloading",
                "operationId": "operation-1",
                "progress": 25.0,
                "bytesReceived": 250,
                "bytesTotal": 1000,
                "etaSeconds": 3.5,
            }
        ),
    ]

    for payload in payloads:
        validate_event_payload(payload)


def test_live_final_sequence_is_optional_and_belongs_only_to_accepted_finals():
    snapshot = state_event(
        {
            "listening": True,
            "voiceEnrollmentActive": False,
            "status": "Listening",
            "backgroundProcessing": False,
            "recordingState": "recording",
            "transcribing": False,
            "current": {"finalSequence": 0},
        }
    )
    validate_event_payload(snapshot)
    final = transcript_event("next", True, session_id="s1", final_sequence=2)
    assert final["finalSequence"] == 2
    for bad_sequence in (-1, True, 1.5, "1", None):
        with pytest.raises(WSContractError, match="finalSequence"):
            validate_event_payload({**snapshot, "current": {"finalSequence": bad_sequence}})
        with pytest.raises(WSContractError, match="finalSequence"):
            validate_event_payload({**final, "finalSequence": bad_sequence})
    for bad_event in ({**final, "isFinal": False}, {**final, "finalSequence": 0}):
        with pytest.raises(WSContractError, match="finalSequence"):
            validate_event_payload(bad_event)


def test_ws_contract_validation_rejects_invalid_payload():
    with pytest.raises(WSContractError):
        validate_event_payload({"type": "status", "status": "Listening"})
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "state",
                    "listening": False,
                    "status": "Stopped",
                    "backgroundProcessing": False,
                    "recordingState": "idle",
                    "transcribing": False,
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(version_event_payload({"type": "transcript", "text": "hello", "isFinal": "yes"}))
    with pytest.raises(WSContractError):
        validate_event_payload(version_event_payload({"type": "error", "message": 42}))
    with pytest.raises(WSContractError):
        validate_event_payload(version_event_payload({"type": "error", "message": "failed", "retryable": "yes"}))
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload({"type": "input_warning", "active": True, "message": "m", "code": 1})
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            {
                "type": "input_warning",
                "apiVersion": WS_API_VERSION,
                "active": True,
                "message": "m",
                "actions": [{"id": "a", "label": "Open"}],
            }
        )
    with pytest.raises(WSContractError):
        validate_event_payload({"type": "history_updated", "apiVersion": "0"})
    with pytest.raises(WSContractError):
        validate_event_payload(version_event_payload({"type": "history_updated", "transcriptId": 123}))
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "post_processing_fallback_used",
                    "eventId": "",
                    "primaryModel": "primary/model",
                    "fallbackModel": "fallback/model",
                    "desktopNotificationAccepted": False,
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "post_processing_fallback_used",
                    "eventId": "fallback:missing-desktop-result",
                    "primaryModel": "primary/model",
                    "fallbackModel": "fallback/model",
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "post_processing_fallback_used",
                    "eventId": "fallback:1",
                    "primaryModel": "primary/model",
                    "fallbackModel": "fallback/model",
                    "desktopNotificationAccepted": False,
                    "reason": 402,
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "post_processing_fallback_used",
                    "eventId": "fallback:1",
                    "primaryModel": "primary/model",
                    "fallbackModel": "fallback/model",
                    "desktopNotificationAccepted": "yes",
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "post_processing_fallback_used",
                    "eventId": "fallback:invalid-category",
                    "primaryModel": "primary/model",
                    "fallbackModel": "fallback/model",
                    "desktopNotificationAccepted": False,
                    "reasonCategory": "raw-provider-body",
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "post_processing_fallback_used",
                    "eventId": "fallback:invalid-status",
                    "primaryModel": "primary/model",
                    "fallbackModel": "fallback/model",
                    "desktopNotificationAccepted": False,
                    "reasonCategory": "provider_error",
                    "primaryFailureStatus": True,
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "frontend_performance_flush",
                    "sourceInstanceId": "webview-123",
                    "heartbeatSequence": 0,
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(meeting_live_status_event("meeting-1", "system", "invalid", 1))
    with pytest.raises(WSContractError):
        validate_event_payload(
            version_event_payload(
                {
                    "type": "meeting_live_status",
                    "meetingId": "meeting-1",
                    "source": "system",
                    "status": "reconnecting",
                    "reconnectCount": -1,
                }
            )
        )
    with pytest.raises(WSContractError):
        validate_event_payload(version_event_payload({"type": "unknown_event"}))


@pytest.mark.usefixtures("controller_database")
@pytest.mark.asyncio
async def test_controller_can_enforce_ws_contract(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setenv("SCRIBER_VALIDATE_WS_CONTRACTS", "1")
    ctl = ScriberWebController(loop)
    with pytest.raises(WSContractError):
        await ctl.broadcast({"type": "status", "status": "Listening"})  # missing listening: bool
