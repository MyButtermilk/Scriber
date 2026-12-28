"""Speechmatics Batch and Agent STT have different language contracts."""

import asyncio
import io
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio

from src.api.live_mic_routes import LiveMicStartCommand
from src.audio_prepare import PreparedProviderAudio
from src.cloud_async_stt import transcribe_with_speechmatics_batch
from src.config import Config
from src.core.provider_audio_formats import AudioInputFormat, AudioSelectionMode
from src.core.provider_errors import ProviderTransportError, SpeechmaticsLanguageRequired
from src.data.job_store import JobType
from src.pipeline import ScriberPipeline
from src.transcript_artifacts import freeze_provider_route
from src.web_api import ScriberWebController, TranscriptRecord


@pytest_asyncio.fixture
async def controller(controller_database, offline_audio_inventory, monkeypatch):
    monkeypatch.setattr(Config, "SPEECHMATICS_API_KEY", "inert-test-key")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(ScriberWebController, "_meeting_maintenance_loop", AsyncMock())
    instance = ScriberWebController(asyncio.get_running_loop())
    try:
        yield instance
    finally:
        await instance.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        instance.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "override", "expected"),
    [
        ("auto", None, "auto"),
        (" AUTO ", "  ", "auto"),
        (None, "auto", "auto"),
        ("", " de ", "de"),
        ("auto", "cmn_en", "cmn_en"),
        ("auto", "not a language", "auto"),
        ("en_ms", "de", "en_ms"),
        ("fr-CA", "de", "fr"),
        ("en-US", "de", "en"),
    ],
)
async def test_speechmatics_batch_language(monkeypatch, language, override, expected):
    if override is None:
        monkeypatch.delenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", raising=False)
    else:
        monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", override)
    upload = AsyncMock(return_value={"results": []})
    await transcribe_with_speechmatics_batch(
        session=object(),
        api_key="inert-test-key",
        audio_source=b"sample",
        filename="sample.wav",
        content_type="audio/wav",
        language=language,
        diarize=False,
        raw_transport=upload,
    )

    upload.assert_awaited_once()
    assert upload.await_args.kwargs["config"] == {
        "type": "transcription",
        "transcription_config": {"language": expected, "operating_point": "enhanced"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("override", "expected"), [("", "auto"), ("es", "es")])
async def test_speechmatics_buffered_batch_freezes_language_before_stop(monkeypatch, override, expected):
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", override)
    route = freeze_provider_route(workload="live_mic", provider="speechmatics_async", language="auto", custom_vocab="")
    upload = AsyncMock(return_value={"results": []})
    pipeline = ScriberPipeline(
        service_name="speechmatics_async",
        execution_route=route.execution_route(),
        speechmatics_batch_raw_transport=upload,
    )
    monkeypatch.setattr(Config, "LANGUAGE", "de-DE")
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "it")
    processor = pipeline._create_stt_service(object())
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "fr")
    await processor._transcribe_wav(io.BytesIO(b"sample"))
    upload.assert_awaited_once()
    assert upload.await_args.kwargs["config"]["transcription_config"]["language"] == expected
    assert pipeline.stt_runtime_configuration()["language"] == route.snapshot_draft().language == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("override", "expected"), [("", "auto"), ("de", "de")])
async def test_speechmatics_file_resume_uses_frozen_language_for_one_upload(
    controller, monkeypatch, tmp_path, override, expected
):
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL", raising=False)
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", override)
    monkeypatch.setattr(Config, "CUSTOM_VOCAB", "Scriber")
    rec = TranscriptRecord(
        id="speechmatics-language",
        title="Example",
        date="Today",
        duration="00:05",
        status="processing",
        type="file",
        language="auto",
    )
    route = controller._freeze_background_provider_route(
        workload="file", provider="speechmatics_async", language="auto"
    )
    job = controller._job_store.enqueue(
        transcript_id=rec.id, job_type=JobType.FILE, payload={"executionRoute": controller._job_execution_route(route)}
    )
    controller._remember_job_id(rec.id, job.id)
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "fr")
    monkeypatch.setattr(Config, "LANGUAGE", "it")
    recovered = await controller._load_or_freeze_background_route(rec, workload="file")
    source = tmp_path / "sample.mp3"
    source.write_bytes(b"sample")
    prepared = PreparedProviderAudio(
        path=source,
        source_format=AudioInputFormat.MP3,
        selected_format=AudioInputFormat.MP3,
        selection_mode=AudioSelectionMode.ORIGINAL_PASSTHROUGH,
        implementation="original_passthrough",
        content_type="audio/mpeg",
        capability_id=recovered.provider_audio_capability_id,
        capability_revision=recovered.provider_audio_capability_revision,
        byte_length=source.stat().st_size,
        generated=False,
    )
    exact = await controller._finalize_prepared_route(rec, recovered, prepared)
    assert controller._persisted_job_execution_route(rec.id)["language"] == expected

    def response(data):
        return nullcontext(SimpleNamespace(status=200, text=AsyncMock(return_value=json.dumps(data))))

    session = Mock()
    session.post.return_value = response({"id": "test-job"})
    session.get.return_value = response({"job": {"status": "rejected"}})
    session.delete.return_value = response({})
    pipeline = ScriberPipeline(
        service_name="speechmatics_async",
        execution_route=exact.execution_route(),
        provider_http_transport=SimpleNamespace(session_view=AsyncMock(return_value=session)),
    )
    with pytest.raises(ProviderTransportError, match="batch_transcription"):
        await pipeline._transcribe_file_direct_prepared(
            source, content_type=prepared.content_type, capability_prepared=True
        )

    session.post.assert_called_once()
    session.get.assert_called_once()
    session.delete.assert_called_once()
    form = session.post.call_args.kwargs["data"]
    fields = {field[0]["name"]: field[2] for field in form._fields}
    assert set(fields) == {"config", "data_file"}
    assert json.loads(fields["config"]) == {
        "type": "transcription",
        "transcription_config": {
            "language": expected,
            "operating_point": "enhanced",
            "additional_vocab": [{"content": "Scriber"}],
            "diarization": "speaker",
        },
    }
    assert route.language == recovered.language == exact.language == expected


@pytest.mark.asyncio
async def test_speechmatics_youtube_format_selection_preserves_auto(controller, monkeypatch):
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL", raising=False)
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", raising=False)
    route = controller._freeze_background_provider_route(
        workload="youtube", provider="speechmatics_async", language="auto"
    )
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "de")
    rec = TranscriptRecord(
        id="speechmatics-youtube",
        title="Example",
        date="Today",
        duration="00:05",
        status="processing",
        type="youtube",
        language="auto",
        source_url="https://youtube.com/watch?v=route-test",
    )
    rec._youtube_prefer_captions = False
    attempt = AsyncMock(side_effect=RuntimeError("stop before download"))
    with (
        patch.object(controller, "_ensure_artifact_transcript_row", new=AsyncMock()),
        patch.object(controller, "_recover_bound_provider_result", new=AsyncMock(return_value=None)),
        patch.object(controller, "_begin_transcript_artifact_async", new=attempt),
        patch("src.web_api.download_youtube_audio", new=AsyncMock()) as download,
        pytest.raises(RuntimeError, match="stop before download"),
    ):
        await controller._run_youtube_transcription(rec, provider=route.provider, frozen_route=route)
    download.assert_not_awaited()
    exact = attempt.await_args.args[1]
    assert exact.audio_input_format_verified is True
    assert exact.language == "auto"


def test_speechmatics_agent_auto_requires_a_language_before_connecting(monkeypatch):
    monkeypatch.setattr(Config, "SPEECHMATICS_API_KEY", "inert-test-key")
    monkeypatch.setattr(Config, "LANGUAGE", "auto")
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", raising=False)

    with pytest.raises(SpeechmaticsLanguageRequired, match="Speechmatics.*language.*Batch"):
        ScriberPipeline(service_name="speechmatics")._create_stt_service(object())


@pytest.mark.asyncio
async def test_speechmatics_direct_auto_rejects_before_opening_a_session(monkeypatch):
    monkeypatch.setattr(Config, "LANGUAGE", "auto")
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", raising=False)
    pipeline = ScriberPipeline(service_name="speechmatics")
    with (
        patch.object(pipeline, "_provider_session", side_effect=AssertionError("unexpected provider session")),
        patch("src.pipeline._analyzer_warmup_enabled", return_value=False),
        pytest.raises(SpeechmaticsLanguageRequired),
    ):
        await pipeline.start()
    assert pipeline._start_done.is_set()
    assert pipeline._provider_request_state == "not_started"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "override", "expected"),
    [("auto", "de", "de"), ("fr-CA", "en", "fr"), ("auto", "en_ms", "en_ms")],
)
async def test_speechmatics_direct_agent_binds_the_selected_language(monkeypatch, language, override, expected):
    monkeypatch.setattr(Config, "SPEECHMATICS_API_KEY", "inert-test-key")
    monkeypatch.setattr(Config, "LANGUAGE", language)
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", override)
    pipeline = ScriberPipeline(service_name="speechmatics")
    monkeypatch.setattr(Config, "LANGUAGE", "es")
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "it")
    service = pipeline._create_stt_service(object())
    try:
        assert service._config.language == expected
    finally:
        await service.cleanup()


@pytest.mark.asyncio
async def test_speechmatics_agent_auto_rejects_before_capture_and_history(controller, monkeypatch):
    monkeypatch.setattr(Config, "DEFAULT_STT_SERVICE", "speechmatics")
    monkeypatch.setattr(Config, "LANGUAGE", "auto")
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", raising=False)
    with (
        patch.object(controller, "broadcast", new=AsyncMock()) as broadcast,
        patch.object(controller, "_show_initializing_overlay_async", side_effect=AssertionError("unexpected overlay")),
        patch("src.web_api._claim_persistent_audio", new=AsyncMock()) as claim,
        patch("src.web_api._create_scriber_pipeline") as pipeline,
    ):
        outcome = await controller.start_live_mic(LiveMicStartCommand(False, None, False))

    assert outcome.status == 400
    assert outcome.payload["provider"] == "speechmatics"
    assert outcome.payload["category"] == "config_invalid"
    assert outcome.payload["code"] == "speechmatics_language_required"
    assert outcome.payload["retryable"] is False
    assert "Batch" in outcome.payload["message"]
    assert any(call.args[0].get("code") == outcome.payload["code"] for call in broadcast.await_args_list)
    claim.assert_not_awaited()
    pipeline.assert_not_called()
    assert controller._current is None
    assert controller._history == []
    assert controller._live_mic_start_in_progress_generation is None
    assert not controller._hot_path_tracers
    assert Config.LANGUAGE == "auto"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "language", "override", "expected"),
    [
        ("speechmatics", "auto", "de", "de"),
        ("speechmatics", "fr-CA", "en", "fr-CA"),
        ("speechmatics_async", "auto", "", "auto"),
        ("speechmatics_async", "auto", "de", "de"),
    ],
)
async def test_speechmatics_live_start_keeps_the_preflight_language(
    controller, monkeypatch, provider, language, override, expected
):
    monkeypatch.setattr(Config, "DEFAULT_STT_SERVICE", provider)
    monkeypatch.setattr(Config, "LANGUAGE", language)
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", override)
    finish = asyncio.Event()

    def settings_changed(**kwargs):
        monkeypatch.setattr(Config, "LANGUAGE", "es")
        monkeypatch.setenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "it")

    with (
        patch("src.web_api.ScriberPipeline", ScriberPipeline),
        patch.object(ScriberPipeline, "start", new=finish.wait),
        patch.object(controller, "_show_initializing_overlay_async", side_effect=settings_changed),
        patch.object(controller, "_pause_idle_mic_prewarm_for_capture", new=AsyncMock(return_value=False)),
        patch.object(controller, "_schedule_live_provider_tls_prewarm"),
        patch.object(controller, "_start_mic_watchdog"),
        patch.object(controller, "broadcast", new=AsyncMock()),
        patch.object(controller, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(controller, "_save_transcript_to_db_async", new=AsyncMock()),
        patch("src.web_api.hide_recording_overlay"),
    ):
        await controller.start_listening()
        try:
            assert Config.LANGUAGE == "es"
            assert controller._current.language == expected
            pipeline = controller._pipeline
            assert pipeline.service_name == provider
            assert pipeline.execution_route["language"] == expected
            assert pipeline.stt_runtime_configuration()["language"] == expected
            if provider == "speechmatics":
                service = pipeline._create_stt_service(object())
                try:
                    assert service._config.language == expected.split("-")[0]
                finally:
                    await service.cleanup()
        finally:
            finish.set()
            await asyncio.wait_for(controller._pipeline_task, timeout=5.0)
