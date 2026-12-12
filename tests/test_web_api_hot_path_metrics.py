import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import database
from src.config import Config
from src.data.latency_metrics_store import LatencyMetricsStore
from src.web_api import ScriberWebController


@pytest.fixture(autouse=True)
def isolate_controller_database(tmp_path, monkeypatch):
    database._close_all_connections()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(Config, "DIAGNOSTIC_LOGGING_ENABLED", True)
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    yield
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("injection_worker", [False, True])
async def test_hot_path_report_persisted_only_once(tmp_path, injection_worker):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-hot-path"

    ctl._start_hot_path_tracer(session_id)
    ctl._emit_workflow_event = MagicMock()

    def paste_done():
        ctl._mark_hot_path(session_id, "first_paste")
        return ctl._emit_hot_path_report_once(session_id)

    emitted = await asyncio.to_thread(paste_done) if injection_worker else paste_done()
    assert emitted is True
    assert ctl._emit_hot_path_report_once(session_id, required_marker=None) is False
    ctl._emit_workflow_event.assert_called_once()
    ctl._clear_hot_path_tracer(session_id)
    ctl.begin_shutdown()
    assert await ctl._wait_for_pending_metric_writes() == 0

    rows = metrics_store.latest(limit=10)
    assert len(rows) == 1
    assert rows[0].session_id == session_id
    assert rows[0].total_ms >= 0.0
    metrics_store.close()


def test_hot_path_late_write_after_loop_close_is_ignored():
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    ctl = MagicMock(_loop=closed_loop)
    ScriberWebController._schedule_hot_path_metric_persist(ctl, "late", {"stop_requested_to_first_paste_ms": 1})
    ctl._metrics_persist_tasks.add.assert_not_called()
    ctl._latency_metrics_store.record.assert_not_called()


@pytest.mark.asyncio
async def test_hot_path_disabled_diagnostics_skip_report_and_queued_write(tmp_path, monkeypatch):
    store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(asyncio.get_running_loop(), latency_metrics_store=store)
    ctl._emit_workflow_event = MagicMock()
    ctl._schedule_hot_path_metric_persist("queued", {"activation_received_to_first_paste_ms": 1})
    monkeypatch.setattr(Config, "DIAGNOSTIC_LOGGING_ENABLED", False)
    ctl._start_hot_path_tracer("disabled")
    ctl._mark_hot_path("disabled", "first_paste")
    assert not await asyncio.to_thread(ctl._emit_hot_path_report_once, "disabled")
    assert await ctl._wait_for_pending_metric_writes() == 0
    monkeypatch.setattr(Config, "DIAGNOSTIC_LOGGING_ENABLED", True)
    assert not ctl._emit_hot_path_report_once("disabled", required_marker=None)
    ctl._emit_workflow_event.assert_not_called()
    assert store.latest(limit=10) == []
    store.close()


@pytest.mark.asyncio
async def test_hot_path_log_separates_encoder_transport_postprocessing_and_paste(tmp_path):
    store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(asyncio.get_running_loop(), latency_metrics_store=store)
    ctl._emit_workflow_event = MagicMock()
    key = "timing"
    ctl._start_hot_path_tracer(key, start_request_timestamp_ns=1)
    for ms, marker in enumerate(
        (
            "stop_requested",
            "encoder_tail_started",
            "encoder_tail_completed",
            "request_started",
            "first_request_chunk_sent",
            "last_request_chunk_sent",
            "response_headers_received",
            "first_response_chunk_received",
            "provider_response_complete",
            "provider_final_received",
            "post_processing_started",
            "post_processing_completed",
            "unlisted_marker",
            "first_paste",
        ),
        start=1,
    ):
        ctl._mark_hot_path(key, marker, timestamp_ns=ms * 1_000_000)

    assert ctl._emit_hot_path_report_once(key)
    assert await ctl._wait_for_pending_metric_writes() == 0
    event = ctl._emit_workflow_event.call_args.kwargs
    meta = event["meta"]
    assert meta["stop_requested_to_encoder_tail_started_ms"] == 1
    assert meta["encoder_tail_started_to_encoder_tail_completed_ms"] == 1
    assert meta["encoder_tail_completed_to_request_started_ms"] == 1
    assert meta["stop_requested_to_request_started_ms"] == 3
    assert meta["request_started_to_first_request_chunk_sent_ms"] == 1
    assert meta["first_request_chunk_sent_to_last_request_chunk_sent_ms"] == 1
    assert meta["last_request_chunk_sent_to_response_headers_received_ms"] == 1
    assert meta["response_headers_received_to_first_response_chunk_received_ms"] == 1
    assert meta["first_response_chunk_received_to_provider_final_received_ms"] == 2
    assert meta["response_headers_received_to_provider_response_complete_ms"] == 2
    assert meta["provider_response_complete_to_provider_final_received_ms"] == 1
    assert meta["provider_final_received_to_post_processing_started_ms"] == 1
    assert meta["post_processing_started_to_post_processing_completed_ms"] == 1
    assert meta["post_processing_completed_to_first_paste_ms"] == 2
    assert meta["provider_final_received_to_first_paste_ms"] == 4
    assert meta["stop_requested_to_first_paste_ms"] == 13
    assert not any("unlisted_marker" in field for field in meta)
    assert len(event["message"]) < 240
    store.close()


@pytest.mark.asyncio
async def test_hot_path_log_is_human_readable_and_keeps_full_report_out_of_message(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    ctl._emit_workflow_event = MagicMock()
    session_id = "af466854-long-timing-session"

    ctl._start_hot_path_tracer(session_id)
    ctl._mark_hot_path(session_id, "mic_ready")
    ctl._mark_hot_path(session_id, "first_audible_audio_frame")
    ctl._mark_hot_path(session_id, "stop_requested")
    ctl._mark_hot_path(session_id, "provider_final_received")
    ctl._mark_hot_path(session_id, "first_paste")

    assert ctl._emit_hot_path_report_once(session_id) is True
    call = ctl._emit_workflow_event.call_args.kwargs

    assert call["message"].startswith("Live mic timing (af466854) · mic ready")
    assert "{" not in call["message"]
    assert len(call["message"]) < 240
    assert set(call["meta"]) == {
        "activation_received_to_mic_ready_ms",
        "activation_received_to_first_audible_audio_frame_ms",
        "stop_requested_to_provider_final_received_ms",
        "stop_requested_to_first_paste_ms",
        "provider_final_received_to_first_paste_ms",
        "measurement_count",
    }
    await ctl._wait_for_pending_metric_writes()
    persisted = metrics_store.latest(limit=1)[0]
    assert len(persisted.segments) > len(call["meta"])


@pytest.mark.asyncio
async def test_hot_path_audio_frame_marker_is_persisted(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-audio-frame"

    ctl._session_id = session_id
    ctl._start_hot_path_tracer(session_id)
    ctl._on_audio_level(0.5, session_id=session_id)
    ctl._mark_hot_path(session_id, "first_paste")
    ctl._emit_hot_path_report_once(session_id)
    await ctl._wait_for_pending_metric_writes()

    rows = metrics_store.latest(limit=10)
    assert len(rows) == 1
    assert "activation_received_to_first_audio_frame_ms" in rows[0].segments
    assert "first_audio_frame_to_first_paste_ms" in rows[0].segments
    assert "activation_received_to_first_audible_audio_frame_ms" in rows[0].segments


@pytest.mark.asyncio
async def test_hot_path_silent_audio_frame_does_not_mark_audible_audio(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-silent-audio-frame"

    ctl._session_id = session_id
    ctl._start_hot_path_tracer(session_id)
    ctl._on_audio_level(0.0, session_id=session_id)
    ctl._mark_hot_path(session_id, "first_paste")
    ctl._emit_hot_path_report_once(session_id)
    await ctl._wait_for_pending_metric_writes()

    rows = metrics_store.latest(limit=10)
    assert len(rows) == 1
    assert "activation_received_to_first_audio_frame_ms" in rows[0].segments
    assert "activation_received_to_first_audible_audio_frame_ms" not in rows[0].segments


@pytest.mark.asyncio
async def test_hot_path_partial_report_can_be_persisted_without_text_injection(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-partial-hot-path"

    ctl._start_hot_path_tracer(session_id)
    ctl._mark_hot_path(session_id, "mic_ready")
    ctl._mark_hot_path(session_id, "first_audio_frame")
    ctl._mark_hot_path(session_id, "stop_requested")
    ctl._mark_hot_path(session_id, "session_finished")

    assert ctl._emit_hot_path_report_once(session_id, required_marker=None) is True
    await ctl._wait_for_pending_metric_writes()

    rows = metrics_store.latest(limit=10)
    assert len(rows) == 1
    assert "activation_received_to_mic_ready_ms" in rows[0].segments
    assert "activation_received_to_first_audio_frame_ms" in rows[0].segments
    assert "stop_requested_to_session_finished_ms" in rows[0].segments
    assert "stop_requested_to_first_paste_ms" not in rows[0].segments


@pytest.mark.asyncio
async def test_hot_path_marks_non_empty_final_transcript_only(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    ctl.broadcast = AsyncMock()
    session_id = "session-final-token"

    ctl._session_id = session_id
    ctl._start_hot_path_tracer(session_id)
    ctl._on_transcription("", True, session_id=session_id)
    ctl._mark_hot_path(session_id, "session_finished")
    assert ctl._emit_hot_path_report_once(session_id, required_marker=None) is True
    await ctl._wait_for_pending_metric_writes()

    rows = metrics_store.latest(limit=10)
    assert "activation_received_to_first_final_token_ms" not in rows[0].segments

    second_id = "session-final-token-text"
    ctl._session_id = second_id
    ctl._start_hot_path_tracer(second_id)
    ctl._on_transcription("hello", True, session_id=second_id)
    ctl._mark_hot_path(second_id, "session_finished")
    assert ctl._emit_hot_path_report_once(second_id, required_marker=None) is True
    await ctl._wait_for_pending_metric_writes()

    rows = metrics_store.latest(limit=10)
    latest = next(row for row in rows if row.session_id == second_id)
    assert "activation_received_to_first_final_token_ms" in latest.segments
    assert "activation_received_to_provider_final_received_ms" in latest.segments
    assert "activation_received_to_transcript_parsed_ms" in latest.segments


@pytest.mark.asyncio
async def test_hot_path_persists_stop_to_injection_breakdown(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-stop-breakdown"

    ctl._start_hot_path_tracer(session_id)
    ctl._mark_hot_path(session_id, "stop_requested")
    ctl._mark_hot_path(session_id, "last_chunk_sent_to_pipeline")
    ctl._mark_hot_path(session_id, "last_chunk_sent")
    ctl._mark_hot_path(session_id, "provider_final_received")
    ctl._mark_hot_path(session_id, "transcript_parsed")
    ctl._mark_hot_path(session_id, "injection_target_validated")
    ctl._mark_hot_path(session_id, "clipboard_set")
    ctl._mark_hot_path(session_id, "paste_requested")
    ctl._mark_hot_path(session_id, "paste")
    ctl._mark_hot_path(session_id, "first_paste")

    assert ctl._emit_hot_path_report_once(session_id) is True
    await ctl._wait_for_pending_metric_writes()

    rows = metrics_store.latest(limit=10)
    latest = next(row for row in rows if row.session_id == session_id)
    assert "stop_requested_to_last_chunk_sent_ms" in latest.segments
    assert "stop_requested_to_last_chunk_sent_to_pipeline_ms" in latest.segments
    assert "last_chunk_sent_to_provider_final_received_ms" in latest.segments
    assert "provider_final_received_to_clipboard_set_ms" in latest.segments
    assert "clipboard_set_to_paste_ms" in latest.segments
    assert "injection_target_validated_to_paste_requested_ms" in latest.segments
    assert "paste_to_first_paste_ms" in latest.segments


@pytest.mark.asyncio
async def test_async_stop_marks_request_before_background_finalization(tmp_path):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(
        loop,
        latency_metrics_store=LatencyMetricsStore(db_path=tmp_path / "metrics.db"),
    )
    session_id = "early-stop"
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._start_hot_path_tracer(session_id)
    ctl.stop_listening = AsyncMock(return_value=None)

    outcome = ctl.request_async_stop_listening()
    snapshot = ctl.get_hot_path_metrics(limit=1, include_active=True)["activeItems"][0]

    assert outcome["stopScheduled"] is True
    assert "stop_requested" in snapshot["markerNames"]
    assert ctl.stop_listening.await_count == 0
    await asyncio.sleep(0)
    assert ctl.stop_listening.await_count == 1


@pytest.mark.asyncio
async def test_hot_path_metrics_summary_exposed(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)

    metrics_store.record("a", {"hotkey_received_to_first_paste_ms": 100.0})
    metrics_store.record("b", {"hotkey_received_to_first_paste_ms": 220.0})

    out = ctl.get_hot_path_metrics(limit=10)
    assert out["summary"]["count"] == 2
    assert len(out["items"]) == 2
    assert out["items"][0]["sessionId"] in {"a", "b"}
    assert out["postProcessing"]["items"] == []


@pytest.mark.asyncio
async def test_post_processing_diagnostics_are_exposed_without_transcript_text(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)

    ctl._record_post_processing_diagnostic(
        {
            "sessionIdPrefix": "abcdef12",
            "transcriptId": "transcript-1",
            "provider": "soniox",
            "model": "google/gemini-2.5-flash-lite:nitro",
            "status": "failure",
            "rawChars": 123,
            "rawWords": 20,
            "promptChars": 1800,
            "maxOutputTokens": 512,
            "deadlineMs": 8000.0,
            "fallbackPolicy": "bounded_cross_provider",
            "openRouterReasoningEffort": "low",
            "openRouterSemanticAttemptLimit": 1,
            "primaryBypassed": True,
            "primaryBypassReason": "credential_rejected",
            "primaryCircuitCooldownMs": None,
            "primaryFailureCode": "invalid_request_error",
            "primaryFailureStatus": 401,
            "fallbackToRaw": True,
            "errorType": "RuntimeError",
            "error": "provider failed",
            "rawText": "private dictated transcript",
        }
    )

    diagnostics = ctl.get_post_processing_diagnostics(limit=5)
    item = diagnostics["latest"]

    assert item["sessionIdPrefix"] == "abcdef12"
    assert item["status"] == "failure"
    assert item["fallbackToRaw"] is True
    assert item["promptChars"] == 1800
    assert item["deadlineMs"] == 8000.0
    assert item["fallbackPolicy"] == "bounded_cross_provider"
    assert item["openRouterReasoningEffort"] == "low"
    assert item["openRouterSemanticAttemptLimit"] == 1
    assert item["primaryBypassed"] is True
    assert item["primaryBypassReason"] == "credential_rejected"
    assert item["primaryCircuitCooldownMs"] is None
    assert item["primaryFailureCode"] == "invalid_request_error"
    assert item["primaryFailureStatus"] == 401
    assert "rawText" not in item
    assert "private dictated transcript" not in str(diagnostics)

    metrics = ctl.get_hot_path_metrics(limit=10)
    assert metrics["postProcessing"]["latest"]["model"] == "google/gemini-2.5-flash-lite:nitro"


@pytest.mark.asyncio
async def test_hot_path_metrics_can_include_active_readiness_snapshot(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-active-readiness"

    ctl._start_hot_path_tracer(session_id)
    ctl._mark_hot_path(session_id, "mic_ready")
    ctl._mark_hot_path(session_id, "first_audio_frame")

    out = ctl.get_hot_path_metrics(limit=10, include_active=True)

    assert out["items"] == []
    assert out["includeActive"] is True
    active = next(item for item in out["activeItems"] if item["sessionId"] == session_id)
    assert active["active"] is True
    assert active["reportEmitted"] is False
    assert active["markerNames"] == [
        "activation_received",
        "button_received",
        "start_request_dispatched",
        "mic_ready",
        "first_audio_frame",
    ]
    assert "activation_received_to_mic_ready_ms" in active["segments"]
    assert "activation_received_to_first_audio_frame_ms" in active["segments"]


@pytest.mark.asyncio
async def test_hot_path_metrics_expose_request_bound_tauri_marker_only_for_its_session(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    marker = {
        "schemaVersion": 1,
        "marker": "hotkey_received",
        "source": "tauri_global_shortcut",
        "runId": "7de1a48651d44f859042b7cbcb30da52",
        "sampleId": "2b3022ee3f404333a1156da089a24962",
        "processId": 4321,
        "qpcTicks": 10_000_000,
        "qpcFrequency": 10_000_000,
        "timestampNs": 1_000_000_000,
    }
    session_id = "session-tauri-marker"

    ctl._start_hot_path_tracer(session_id, tauri_hotkey_marker=marker)
    ctl._mark_hot_path(session_id, "mic_ready", timestamp_ns=1_125_000_000)
    ctl._start_hot_path_tracer("ordinary-session")

    out = ctl.get_hot_path_metrics(limit=10, include_active=True)
    active = next(item for item in out["activeItems"] if item["sessionId"] == session_id)
    ordinary = next(item for item in out["activeItems"] if item["sessionId"] == "ordinary-session")

    assert active["tauriHotkeyReceived"] == marker
    assert active["segments"]["hotkey_received_to_mic_ready_ms"] == 125.0
    assert "tauriHotkeyReceived" not in ordinary
    assert "hotkey_received" not in ordinary["markerNames"]
    assert "button_received" in ordinary["markerNames"]


@pytest.mark.asyncio
async def test_overlay_commands_mark_hot_path_readiness_segments(tmp_path):
    loop = asyncio.get_running_loop()
    metrics_store = LatencyMetricsStore(db_path=tmp_path / "metrics.db")
    ctl = ScriberWebController(loop, latency_metrics_store=metrics_store)
    session_id = "session-overlay-readiness"

    ctl._start_hot_path_tracer(session_id)
    task = ctl._schedule_overlay_command(
        "initializing",
        lambda: {"success": True, "timingsMs": {"total": 4.0}},
        session_id=session_id,
    )
    assert task is not None
    await task

    out = ctl.get_hot_path_metrics(limit=10, include_active=True)
    active = next(item for item in out["activeItems"] if item["sessionId"] == session_id)

    assert active["markerNames"] == [
        "activation_received",
        "button_received",
        "start_request_dispatched",
        "overlay_initializing_scheduled",
        "overlay_initializing_started",
        "overlay_initializing_done",
    ]
    assert "overlay_initializing_scheduled_to_overlay_initializing_done_ms" in active["segments"]
    assert "activation_received_to_overlay_initializing_done_ms" in active["segments"]
