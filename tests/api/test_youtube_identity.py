"""Video identity at the metadata, admission, resume and legacy database boundaries."""

import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from multidict import MultiDict

from src import database, web_api
from src.api import youtube_routes
from src.data.import_identity import DuplicateImport, ImportSource, youtube_key
from src.youtube_api import UNSUPPORTED_YOUTUBE_URL_MESSAGE

VIDEO = "AbC1234_Efg"
OTHER = "ZZZ1234_Efg"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"
AMBIGUOUS = f"{WATCH}#/watch?v={OTHER}"


@pytest.mark.asyncio
async def test_conflicting_video_details_are_rejected_before_api_access(monkeypatch):
    key = Mock(side_effect=AssertionError("Must not start a metadata request"))
    monkeypatch.setattr(youtube_routes, "_configured_api_key", key)
    for query in (
        [("url", WATCH), ("id", OTHER)],
        [("url", AMBIGUOUS), ("id", VIDEO)],
        [("id", VIDEO), ("id", OTHER)],
        [("url", WATCH), ("url", f"https://youtu.be/{OTHER}")],
    ):
        response = await youtube_routes.video(SimpleNamespace(query=MultiDict(query)))
        assert response.status == 400, f"{query=}"
        assert json.loads(response.text) == {
            "code": "unsupported_youtube_url",
            "message": UNSUPPORTED_YOUTUBE_URL_MESSAGE,
        }, f"{query=}"
    key.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["", "check", "allow"])
async def test_invalid_source_fails_before_duplicate_lookup_and_provider_planning(policy):
    controller = SimpleNamespace(
        check_import_duplicate=AsyncMock(),
        _provider_candidates=Mock(side_effect=AssertionError("Must not start provider planning")),
    )
    controller.start_youtube_transcription = partial(
        web_api.ScriberWebController.start_youtube_transcription, controller
    )
    invalid_payloads = (
        {"url": AMBIGUOUS},
        {"url": f"{WATCH}X"},
        {"url": f"https://www.youtube.com/e/{OTHER}?v={VIDEO}&secret=hidden"},
        {"url": f"https://www.youtube.com/watch?x=1;v={OTHER}&v={VIDEO}"},
        {"url": f"https://www.youtube.com/@name/live?v={VIDEO}"},
        {"url": f"https://youtu.be/abc?v={VIDEO}"},
        {"url": WATCH, "videoId": OTHER},
        {"url": f"https://www.youtube.com/shorts/{VIDEO}?v={OTHER}", "videoId": OTHER},
    )
    for payload in invalid_payloads:
        request = SimpleNamespace(
            app={youtube_routes.APP_YOUTUBE_SERVICE: SimpleNamespace(controller=controller)},
            query=MultiDict({"duplicates": policy} if policy else {}),
            json=AsyncMock(return_value=dict(payload)),
        )
        response = await youtube_routes.transcribe(request)
        assert response.status == 400, f"{policy=} {payload=}"
        assert json.loads(response.text) == {"message": UNSUPPORTED_YOUTUBE_URL_MESSAGE}, f"{policy=} {payload=}"
    controller.check_import_duplicate.assert_not_awaited()
    controller._provider_candidates.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [None, "Previously paid result"])
async def test_ambiguous_queued_source_can_only_finish_from_an_already_bound_result(saved, monkeypatch):
    rec = web_api.TranscriptRecord(
        id="legacy",
        title="Synthetic",
        date="Today",
        duration="00:00",
        status="processing",
        type="youtube",
        language="de",
        source_url=AMBIGUOUS,
        _youtube_prefer_captions=True,
    )
    controller = SimpleNamespace(
        _ensure_artifact_transcript_row=AsyncMock(),
        _recover_bound_provider_result=AsyncMock(return_value=saved),
        _finalize_youtube_content=AsyncMock(),
        _save_transcript_to_db_async=AsyncMock(),
        _broadcast_history_updated=AsyncMock(),
    )
    controller._finish_media_job = partial(web_api.ScriberWebController._finish_media_job, controller)
    external = AsyncMock(side_effect=AssertionError("Must not start new work"))
    for operation in ("download_youtube_audio", "download_youtube_transcript", "_create_scriber_pipeline_off_loop"):
        monkeypatch.setattr(web_api, operation, external)
    route = SimpleNamespace(provider="soniox")
    await web_api.ScriberWebController._run_youtube_transcription(
        controller, rec, provider=route.provider, frozen_route=route
    )
    external.assert_not_called()
    controller._recover_bound_provider_result.assert_awaited_once_with(rec, route)
    if saved is not None:
        controller._finalize_youtube_content.assert_awaited_once()
        assert controller._finalize_youtube_content.await_args.kwargs["content"] == saved
    else:
        controller._finalize_youtube_content.assert_not_awaited()
        assert rec.status == "failed"
        assert rec.media_error == UNSUPPORTED_YOUTUBE_URL_MESSAGE
        controller._save_transcript_to_db_async.assert_awaited_once_with(rec, terminal_parent_transition=True)
        controller._broadcast_history_updated.assert_awaited_once_with(record=rec, reason="job_done")


def test_stale_youtube_keys_are_revalidated_only_on_matching_candidates(tmp_path, monkeypatch):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "synthetic.db")
    try:
        database.init_database()
        conn = database._get_connection()
        source = ImportSource("youtube", VIDEO.encode(), check_duplicates=True)
        rows = [(str(i), f"https://youtu.be/{i:011}", f"{i:011}".encode()) for i in range(1000)]
        rows.extend(
            [
                ("ambiguous", AMBIGUOUS, source.key),
                ("untagged", AMBIGUOUS, None),
                ("wrong", f"https://youtu.be/{OTHER}", source.key),
            ]
        )
        with conn:
            conn.executemany(
                """INSERT INTO transcripts
                   (id, source_url, import_key, type, status, title, date, duration, language, content, created_at, updated_at)
                   VALUES (?, ?, ?, 'youtube', 'completed', 'Synthetic', '', '', 'de', 'Readable text', '2025', '2025')""",
                rows,
            )
        database.init_database()
        assert conn.execute("SELECT import_key FROM transcripts WHERE id = 'untagged'").fetchone()[0] is None
        validate = Mock(wraps=youtube_key)
        conn.create_function("scriber_youtube_key", 1, validate, deterministic=True)
        database.check_import_duplicate(source)
        assert validate.call_count == 2
        database.save_transcript(
            {"id": "valid", "sourceUrl": WATCH, "type": "youtube", "status": "completed", "content": "Valid text"},
            import_source=source,
        )
        with pytest.raises(DuplicateImport) as match:
            database.check_import_duplicate(source)
        assert match.value.metadata["id"] == "valid"
    finally:
        database._close_all_connections()
