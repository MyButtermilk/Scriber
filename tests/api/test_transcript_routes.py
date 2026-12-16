"""Transcript routes exercised without web_api.create_app."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.transcript_routes import (
    SummaryOutcome,
    TranscriptDocumentRenderCommand,
    TranscriptDocumentRendererPort,
    TranscriptRecovery,
    TranscriptsControllerPort,
    TranscriptView,
    register_transcript_routes,
)


@dataclass(frozen=True)
class _View:
    id: str = "t-1"
    title: str = "Weekly sync"
    content: str = "hello world"
    summary: str = ""
    summary_format: str = "markdown"
    status: str = "completed"
    date: str = "2026-08-14"
    duration: str = "00:10"


@dataclass(frozen=True)
class _Outcome:
    kind: str
    summary: str = ""
    message: str = ""


@dataclass
class _Deleted:
    title: str = "Weekly sync"


class _StubController:
    def __init__(self) -> None:
        self.view: _View | None = _View()
        self.stored: dict[str, Any] | None = {"id": "t-1"}
        self.recovery: TranscriptRecovery | None = None
        self.recovery_error: Exception | None = None
        self.outcome = _Outcome(kind="completed", summary="<p>done</p>")
        self.delete_result: tuple[str, Any] = ("deleted", _Deleted())
        self.cancel_result = True
        self.has_record = True
        self.list_error: Exception | None = None
        self.list_calls: list[dict] = []

    async def list_transcripts(self, **kwargs) -> dict[str, Any]:
        if self.list_error is not None:
            raise self.list_error
        self.list_calls.append(kwargs)
        return {"items": [], **kwargs}

    async def get_transcript(self, transcript_id: str) -> dict[str, Any] | None:
        return self.stored

    async def transcript_status(self, transcript_id: str) -> dict[str, Any] | None:
        if self.stored is None:
            return None
        return {
            "id": transcript_id,
            "type": self.stored.get("type", "file"),
            "status": self.stored.get("status", "completed"),
            "step": self.stored.get("step", ""),
            "updatedAt": self.stored.get("updatedAt", ""),
            "summaryFormat": self.stored.get("summaryFormat", "markdown"),
            "summaryStatus": self.stored.get("summaryStatus", "idle"),
            "summaryError": self.stored.get("summaryError", ""),
            "summaryUpdatedAt": self.stored.get("summaryUpdatedAt", ""),
            "summaryRunning": bool(self.stored.get("summaryRunning", False)),
            "contentLength": len(str(self.stored.get("content") or "")),
            "summaryLength": len(str(self.stored.get("summary") or "")),
        }

    async def transcript_recovery(self, transcript_id: str) -> TranscriptRecovery | None:
        if self.recovery_error:
            raise self.recovery_error
        return self.recovery

    async def recent_transcripts_for_tray(self) -> dict[str, Any]:
        if self.list_error is not None:
            raise self.list_error
        return {"items": [self.stored] if self.stored else []}

    async def transcript_for_tray_copy(self, transcript_id: str) -> dict[str, Any] | None:
        if self.list_error is not None:
            raise self.list_error
        return self.stored

    async def transcript_view(self, transcript_id: str) -> _View | None:
        return self.view

    def has_transcript_record(self, transcript_id: str) -> bool:
        return self.has_record

    async def delete_transcript_record(self, transcript_id: str, **_kwargs) -> tuple[str, Any]:
        return self.delete_result

    async def cancel_transcript(self, transcript_id: str) -> bool:
        return self.cancel_result

    async def summarize_transcript(self, transcript_id: str) -> _Outcome:
        return self.outcome


class _StubRenderer:
    async def render(
        self,
        command: TranscriptDocumentRenderCommand,
    ) -> tuple[bytes, str, str]:
        return b"BYTES", "application/pdf", "pdf"


async def _client(
    controller: _StubController,
    *,
    renderer: TranscriptDocumentRendererPort | None = None,
) -> TestClient:
    app = web.Application()
    register_transcript_routes(
        app,
        controller=controller,
        renderer=renderer or _StubRenderer(),
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_list_parses_pagination_and_falls_back_on_junk():
    controller = _StubController()
    client = await _client(controller)
    try:
        await client.get("/api/transcripts", params={"offset": "10", "limit": "5", "q": "sync"})
        await client.get("/api/transcripts", params={"offset": "x", "limit": "y"})
    finally:
        await client.close()

    assert controller.list_calls[0]["offset"] == 10
    assert controller.list_calls[0]["limit"] == 5
    assert controller.list_calls[0]["query"] == "sync"
    assert controller.list_calls[1]["offset"] == 0
    assert controller.list_calls[1]["limit"] == 50


@pytest.mark.asyncio
async def test_list_reports_a_rejected_query_as_400():
    controller = _StubController()
    controller.list_error = ValueError("limit is too large")
    client = await _client(controller)
    try:
        response = await client.get("/api/transcripts")
        assert response.status == 400
        assert (await response.json())["message"] == "limit is too large"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_detail_reports_a_missing_transcript():
    controller = _StubController()
    controller.stored = None
    client = await _client(controller)
    try:
        assert (await client.get("/api/transcripts/t-1")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_recovery_view_is_explicit_minimal_and_never_cached():
    controller = _StubController()
    controller.stored = {"id": "t-1", "content": "private text", "summary": "private summary"}
    controller.recovery = TranscriptRecovery("t-1", "youtube", "failed", True)
    client = await _client(controller)
    try:
        path = "/api/transcripts/t-1"
        for suffix in ("", "?view=detail", "?other=recovery"):
            assert await (await client.get(path + suffix)).json() == controller.stored
        response = await client.get(path + "?view=recovery")
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {"id": "t-1", "type": "youtube", "status": "failed", "resumeAvailable": True}

        controller.recovery = None
        missing = await client.get(path + "?view=recovery")
        assert missing.status == 404
        assert missing.headers["Cache-Control"] == "no-store"
        controller.recovery_error = OSError("private C:/file/path")
        unavailable = await client.get(path + "?view=recovery")
        assert unavailable.status == 503
        assert unavailable.headers["Cache-Control"] == "no-store"
        assert await unavailable.json() == {"message": "Could not check saved progress."}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_tray_reads_use_the_durable_boundary_and_disable_caching():
    controller = _StubController()
    controller.stored = {"id": "t-1", "status": "completed", "content": "current text"}
    client = await _client(controller)
    try:
        recent = await client.get("/api/transcripts/recent")
        assert (await recent.json())["items"] == [controller.stored]
        assert recent.headers["Cache-Control"] == "no-store"
        copied = await client.get("/api/transcripts/t-1/copy")
        assert await copied.json() == controller.stored
        assert copied.headers["Cache-Control"] == "no-store"
        controller.stored = None
        assert (await client.get("/api/transcripts/t-1/copy")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["recent", "t-1/copy"])
async def test_tray_storage_errors_are_not_reported_as_empty_history_or_leaked(path):
    controller = _StubController()
    controller.list_error = RuntimeError("private transcript and secret URL")
    client = await _client(controller)
    try:
        response = await client.get(f"/api/transcripts/{path}")
        assert response.status == 503
        assert "private" not in await response.text()
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delete_status", "expected"),
    [("deleted", 200), ("not_found", 404), ("busy", 409), ("persistence_error", 500)],
)
async def test_delete_maps_every_store_outcome(delete_status, expected):
    controller = _StubController()
    controller.delete_result = (delete_status, _Deleted())
    client = await _client(controller)
    try:
        assert (await client.delete("/api/transcripts/t-1")).status == expected
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_delete_treats_a_missing_record_as_not_found_even_when_reported_deleted():
    controller = _StubController()
    controller.delete_result = ("deleted", None)
    client = await _client(controller)
    try:
        assert (await client.delete("/api/transcripts/t-1")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("completed", 200),
        ("not_found", 404),
        ("empty_content", 400),
        ("not_completed", 400),
        ("already_running", 409),
        ("rejected", 400),
        ("failed", 500),
    ],
)
async def test_summary_outcome_maps_onto_status_codes(kind, expected):
    controller = _StubController()
    controller.outcome = _Outcome(kind=kind, summary="<p>done</p>")
    client = await _client(controller)
    try:
        response = await client.post("/api/transcripts/t-1/summarize")
        assert response.status == expected
        payload = await response.json()
        if kind == "completed":
            assert payload == {"success": True, "summary": "<p>done</p>", "summaryFormat": "html"}
        else:
            assert payload["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_summary_prefers_the_controller_message_over_the_default():
    controller = _StubController()
    controller.outcome = _Outcome(kind="not_found", message="Transcript was deleted while summarization was running")
    client = await _client(controller)
    try:
        response = await client.post("/api/transcripts/t-1/summarize")
        assert response.status == 404
        assert "deleted while summarization" in (await response.json())["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_cancel_separates_unknown_from_idle():
    controller = _StubController()
    client = await _client(controller)
    try:
        assert (await client.post("/api/transcripts/t-1/cancel")).status == 200

        controller.cancel_result = False
        idle = await client.post("/api/transcripts/t-1/cancel")
        assert idle.status == 400
        assert (await idle.json())["message"] == "Transcription is not running"

        controller.has_record = False
        assert (await client.post("/api/transcripts/t-1/cancel")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_export_rejects_an_unsupported_format_before_reading_anything():
    controller = _StubController()

    class ExplodingRenderer:
        async def render(
            self,
            command: TranscriptDocumentRenderCommand,
        ) -> tuple[bytes, str, str]:
            raise AssertionError("an unsupported format must not reach the renderer")

    client = await _client(controller, renderer=ExplodingRenderer())
    try:
        response = await client.get("/api/transcripts/t-1/export/txt")
        assert response.status == 400
        assert "pdf" in (await response.json())["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_export_requires_content():
    controller = _StubController()
    controller.view = replace(_View(), content="")
    client = await _client(controller)
    try:
        response = await client.get("/api/transcripts/t-1/export/pdf")
        assert response.status == 400
        assert (await response.json())["message"] == "Transcript has no content to export"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_export_sanitises_the_filename_from_the_title():
    controller = _StubController()
    controller.view = replace(_View(), title='Q3 "review"/notes')
    client = await _client(controller)
    try:
        response = await client.get("/api/transcripts/t-1/export/pdf")
        assert response.status == 200
        assert await response.read() == b"BYTES"
        disposition = response.headers["Content-Disposition"]
        quoted = disposition.split("filename=", 1)[1].split(";", 1)[0]
        assert '"' not in quoted[1:-1]
        assert "/" not in quoted
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_export_reports_a_missing_renderer_dependency_as_500():
    controller = _StubController()

    class MissingDependencyRenderer:
        async def render(
            self,
            command: TranscriptDocumentRenderCommand,
        ) -> tuple[bytes, str, str]:
            raise ImportError("reportlab is not installed")

    client = await _client(controller, renderer=MissingDependencyRenderer())
    try:
        response = await client.get("/api/transcripts/t-1/export/pdf")
        assert response.status == 500
        assert "reportlab" in (await response.json())["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_document_export_returns_the_structured_webview_render_input():
    controller = _StubController()
    controller.view = replace(
        _View(),
        title='Q3 "review"/notes',
        summary="<section><h2>Title</h2><p>Standfirst</p></section>",
        summary_format="HTML",
    )

    class ExplodingRenderer:
        async def render(
            self,
            command: TranscriptDocumentRenderCommand,
        ) -> tuple[bytes, str, str]:
            raise AssertionError("the structured document must not reach the byte renderer")

    client = await _client(controller, renderer=ExplodingRenderer())
    try:
        response = await client.get("/api/transcripts/t-1/export/document")
        assert response.status == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "Content-Disposition" not in response.headers
        assert await response.json() == {
            "apiVersion": "1",
            "kind": "transcript",
            "title": 'Q3 "review"/notes',
            "date": "2026-08-14",
            "duration": "00:10",
            "content": "hello world",
            "summary": "<section><h2>Title</h2><p>Standfirst</p></section>",
            "summaryFormat": "html",
            "filenameStem": "Q3 reviewnotes",
        }
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_document_export_accepts_a_summary_without_transcript_text():
    controller = _StubController()
    controller.view = replace(_View(), content="", summary="## Heading")
    client = await _client(controller)
    try:
        response = await client.get("/api/transcripts/t-1/export/document")
        assert response.status == 200
        payload = await response.json()
        assert payload["content"] == ""
        assert payload["summaryFormat"] == "markdown"

        controller.view = replace(_View(), content="", summary="")
        empty = await client.get("/api/transcripts/t-1/export/document")
        assert empty.status == 400

        controller.view = None
        assert (await client.get("/api/transcripts/t-1/export/document")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_export_reports_an_unknown_transcript():
    controller = _StubController()
    controller.view = None
    client = await _client(controller)
    try:
        assert (await client.get("/api/transcripts/t-1/export/pdf")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_transcript_status_view_returns_compact_metadata():
    controller = _StubController()
    controller.stored = {
        "id": "t-1",
        "type": "file",
        "status": "completed",
        "step": "Summarizing",
        "updatedAt": "2026-08-14T10:00:00Z",
        "summaryFormat": "html",
        "summaryStatus": "pending",
        "summaryError": "",
        "summaryUpdatedAt": "",
        "summaryRunning": True,
        "content": "word " * 1000,
        "summary": "",
    }
    client = await _client(controller)
    try:
        resp = await client.get("/api/transcripts/t-1?view=status")
        assert resp.status == 200
        assert resp.headers.get("Cache-Control") == "no-store"
        payload = await resp.json()
        assert payload["status"] == "completed"
        assert payload["summaryStatus"] == "pending"
        assert payload["summaryRunning"] is True
        assert payload["contentLength"] == 5000
        assert payload["summaryLength"] == 0
        assert "content" not in payload
        assert "summary" not in payload
    finally:
        await client.close()


def test_controller_adapter_matches_the_transcript_port(assert_protocol_contract):
    from src.web_api import ScriberWebController

    assert_protocol_contract(
        TranscriptsControllerPort,
        ScriberWebController,
        methods={
            "list_transcripts",
            "get_transcript",
            "transcript_status",
            "transcript_recovery",
            "recent_transcripts_for_tray",
            "transcript_for_tray_copy",
            "transcript_view",
            "has_transcript_record",
            "delete_transcript_record",
            "cancel_transcript",
            "summarize_transcript",
        },
        returns={
            "transcript_recovery": TranscriptRecovery | None,
            "transcript_view": TranscriptView | None,
            "summarize_transcript": SummaryOutcome,
        },
    )


def test_renderer_adapter_matches_the_transcript_port(assert_protocol_contract):
    from src.web_api import _TranscriptDocumentRenderer

    assert_protocol_contract(
        TranscriptDocumentRendererPort,
        _TranscriptDocumentRenderer,
        methods={"render"},
        returns={"render": tuple[bytes, str, str]},
    )
