import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.frames.frames import CancelFrame, EndFrame, ErrorFrame
from pipecat.processors.frame_processor import FrameDirection

from src.smallest_stt import (
    SmallestRealtimeSTTService,
    format_smallest_utterances_to_scriber_text,
    smallest_language_code,
    smallest_transcript_payload_to_text,
)


def test_smallest_language_code_maps_auto_to_multieu():
    assert smallest_language_code("auto") == "multi-eu"
    assert smallest_language_code("") == "multi-eu"
    assert smallest_language_code("de-DE") == "de"


def test_smallest_transcript_payload_prefers_speaker_utterances():
    payload = {
        "transcription": "plain",
        "utterances": [
            {"speaker": "speaker_0", "text": "Hello"},
            {"speaker": "speaker_1", "text": "Hi"},
            {"speaker": "speaker_0", "text": "Again"},
        ],
    }

    assert smallest_transcript_payload_to_text(payload, prefer_speaker_labels=True) == (
        "[Speaker 1]: Hello\n\n[Speaker 2]: Hi\n\n[Speaker 1]: Again"
    )
    assert smallest_transcript_payload_to_text(payload, prefer_speaker_labels=False) == "plain"


def test_format_smallest_utterances_without_speakers():
    assert format_smallest_utterances_to_scriber_text([{"text": "Hello"}, {"transcript": "world"}]) == (
        "Hello\n\nworld"
    )


def test_format_smallest_utterances_preserves_numeric_speaker_zero():
    assert (
        format_smallest_utterances_to_scriber_text(
            [
                {"speaker": 0, "text": "First"},
                {"speaker": 1, "text": "Second"},
            ]
        )
        == "[Speaker 1]: First\n\n[Speaker 2]: Second"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("messages", "reconnect", "frame", "reported"),
    [
        ([{"transcript": "last words"}], False, EndFrame(), True),
        ([{"transcript": "last words"}], True, EndFrame(), True),
        ([{"transcript": "last words"}], False, CancelFrame(), False),
        ([{"transcript": "last"}, {"transcript": "last words", "is_final": True}], True, EndFrame(), False),
        ([{"transcript": "last"}, {"transcript": "", "is_last": True}], False, EndFrame(), False),
        ([], True, EndFrame(), False),
    ],
)
async def test_unconfirmed_last_words_are_reported_once(messages, reconnect, frame, reported):
    service = SmallestRealtimeSTTService(api_key="test-key")
    service.push_frame = AsyncMock()
    for message in messages:
        await service._handle_response(json.dumps(message), FrameDirection.DOWNSTREAM)
    if reconnect:
        connection = SimpleNamespace(closed=False, send_str=AsyncMock(), close=AsyncMock())
        service._session = SimpleNamespace(ws_connect=AsyncMock(return_value=connection))
        service._receive_responses = AsyncMock()
        assert await service._ensure_connected(FrameDirection.DOWNSTREAM)

    with patch("src.smallest_stt.FrameProcessor.process_frame", AsyncMock()):
        await service.process_frame(frame, FrameDirection.DOWNSTREAM)

    errors = [call.args[0] for call in service.push_frame.call_args_list if isinstance(call.args[0], ErrorFrame)]
    assert len(errors) == int(reported)
    assert all("connection" not in error.error.lower() for error in errors)  # Would stop the microphone.
