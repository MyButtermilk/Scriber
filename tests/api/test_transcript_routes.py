"""Transcript routes exercised without web_api.create_app."""

from __future__ import annotations

import ntpath
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import unquote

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
    created_at: str = ""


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
    def __init__(self) -> None:
        self.commands: list[TranscriptDocumentRenderCommand] = []

    async def render(
        self,
        command: TranscriptDocumentRenderCommand,
    ) -> tuple[bytes, str, str]:
        self.commands.append(command)
        if command.export_format == "docx":
            return b"BYTES", "application/octet-stream", "docx"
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
async def test_list_and_detail_parse_pagination_and_map_errors():
    controller = _StubController()
    client = await _client(controller)
    try:
        await client.get("/api/transcripts", params={"offset": "10", "limit": "5", "q": "sync"})
        await client.get("/api/transcripts", params={"offset": "x", "limit": "y"})
        assert controller.list_calls[0]["offset"] == 10
        assert controller.list_calls[0]["limit"] == 5
        assert controller.list_calls[0]["query"] == "sync"
        assert controller.list_calls[1]["offset"] == 0
        assert controller.list_calls[1]["limit"] == 50

        controller.list_error = ValueError("limit is too large")
        rejected = await client.get("/api/transcripts")
        assert rejected.status == 400 and (await rejected.json())["message"] == "limit is too large"

        controller.stored = None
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
async def test_tray_reads_use_durable_boundary_disable_caching_and_redact_storage_errors():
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

        controller.list_error = RuntimeError("private transcript and secret URL")
        for path in ("recent", "t-1/copy"):
            response = await client.get(f"/api/transcripts/{path}")
            assert response.status == 503
            assert "private" not in await response.text()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_delete_maps_every_store_outcome():
    controller = _StubController()
    client = await _client(controller)
    try:
        for delete_status, record, expected in (
            ("deleted", _Deleted(), 200),
            ("deleted", None, 404),
            ("not_found", _Deleted(), 404),
            ("busy", _Deleted(), 409),
            ("busy", None, 409),
            ("persistence_error", _Deleted(), 500),
            ("persistence_error", None, 500),
        ):
            controller.delete_result = (delete_status, record)
            assert (await client.delete("/api/transcripts/t-1")).status == expected, (
                f"{delete_status=} record_present={record is not None}"
            )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_summary_outcomes_map_onto_status_codes_and_preserve_custom_message():
    controller = _StubController()
    client = await _client(controller)
    try:
        for kind, expected in (
            ("completed", 200),
            ("not_found", 404),
            ("empty_content", 400),
            ("not_completed", 400),
            ("already_running", 409),
            ("rejected", 400),
            ("failed", 500),
        ):
            controller.outcome = _Outcome(kind=kind, summary="<p>done</p>")
            response = await client.post("/api/transcripts/t-1/summarize")
            assert response.status == expected, f"{kind=}"
            payload = await response.json()
            if kind == "completed":
                assert payload == {"success": True, "summary": "<p>done</p>", "summaryFormat": "html"}, f"{kind=}"
            else:
                assert payload["message"], f"{kind=}"

        controller.outcome = _Outcome(
            kind="not_found", message="Transcript was deleted while summarization was running"
        )
        custom = await client.post("/api/transcripts/t-1/summarize")
        assert custom.status == 404 and "deleted while summarization" in (await custom.json())["message"]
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
async def test_export_validates_format_content_missing_record_and_sanitises_filename():
    controller = _StubController()
    controller.view = replace(_View(), title='Q3 "review"/notes')
    client = await _client(controller)
    try:
        bad_fmt = await client.get("/api/transcripts/t-1/export/txt")
        assert bad_fmt.status == 400 and "pdf" in (await bad_fmt.json())["message"]

        ok = await client.get("/api/transcripts/t-1/export/pdf")
        assert ok.status == 200 and await ok.read() == b"BYTES"
        quoted = ok.headers["Content-Disposition"].split("filename=", 1)[1].split(";", 1)[0]
        assert '"' not in quoted[1:-1] and "/" not in quoted

        controller.view = replace(_View(), content="")
        empty = await client.get("/api/transcripts/t-1/export/pdf")
        assert empty.status == 400 and (await empty.json())["message"] == "Transcript has no content to export"

        controller.view = None
        assert (await client.get("/api/transcripts/t-1/export/pdf")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "suffix", "summary"),
    [("", "Summary", None), ("&locale=de", "Zusammenfassung", "Zusammenfassung"), ("&locale=unknown", "Summary", None)],
)
async def test_summary_export_filename_is_readable_to_the_app_and_matches_document_locale(query, suffix, summary):
    rendered = []

    class CaptureRenderer:
        async def render(self, command: TranscriptDocumentRenderCommand) -> tuple[bytes, str, str]:
            rendered.append(command)
            return b"BYTES", "application/pdf", "pdf"

    controller = _StubController()
    controller.view = replace(_View(), title="Weekly", summary="Kurzer Bericht")
    client = await _client(controller, renderer=CaptureRenderer())
    try:
        response = await client.get(f"/api/transcripts/t-1/export/pdf?variant=summary{query}")
        assert response.status == 200 and await response.read() == b"BYTES"
        assert response.headers["Access-Control-Expose-Headers"] == "Content-Disposition"
        assert f'filename="Weekly - {suffix}.pdf"' in response.headers["Content-Disposition"]
        command = rendered[0]
        assert command.content == "" and command.summary == "Kurzer Bericht"
        assert (command.document_labels or {}).get("summary") == summary
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created", "stored", "de", "en"),
    [
        ("2026-12-29T14:30:25.123", "Today, 14:30", "29.12.2026, 14:30", "2026-12-29, 14:30"),
        ("2026-12-28T23:59:00Z", "Yesterday", "28.12.2026, 23:59+00:00", "2026-12-28, 23:59+00:00"),
        ("2026-03-01", "Today", "01.03.2026", "2026-03-01"),
        ("", "Today, 14:30", "Heute, 14:30", "Today, 14:30"),
        ("malformed", "Yesterday", "Gestern", "Yesterday"),
        ("", "Today", "Heute", "Today"),
        ("", "Today, 25:61", "Today, 25:61", "Today, 25:61"),
        ("", "Yesterday in Berlin", "Yesterday in Berlin", "Yesterday in Berlin"),
        ("", "2026-12-20", "2026-12-20", "2026-12-20"),
    ],
)
async def test_export_uses_creation_time_or_only_translates_known_legacy_labels(created, stored, de, en):
    controller = _StubController()
    controller.view = replace(_View(), created_at=created, date=stored, summary="Today, 14:30")
    renderer = _StubRenderer()
    client = await _client(controller, renderer=renderer)
    try:
        for locale, expected in (("de", de), ("en", en)):
            for path in ("pdf?", "pdf?variant=summary&", "docx?"):
                response = await client.get(f"/api/transcripts/t-1/export/{path}locale={locale}")
                assert response.status == 200
                assert renderer.commands[-1].date == expected
                assert renderer.commands[-1].summary == "Today, 14:30"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_export_filenames_keep_windows_safe_punctuation_and_protect_both_header_forms():
    controller = _StubController()
    client = await _client(controller)
    try:
        for title, stem in (
            ("Budget 1.2", "Budget 1.2"),
            ("Budget 12", "Budget 12"),
            ("C++", "C++"),
            ("C#", "C#"),
            ("CON", "_CON"),
            ("CON" + " " * 154 + "1", "_CON"),
            ("Budget " + "x" * 50 + " 1", "Budget " + "x" * 50 + " 1"),
            ("Budget " + "x" * 50 + " 2", "Budget " + "x" * 50 + " 2"),
            ("lpt1.notes", "_lpt1.notes"),
            ("CONOUT$", "_CONOUT$"),
            ("LPT¹", "_LPT¹"),
            ("  Plan.  ", "Plan"),
            ("", "Transkript"),
            ("   ", "Transkript"),
            ("Prüfung – Küste / André", "Prüfung – Küste _ André"),
            ('A:;"/\\<>|?*\r\nX-Test', "A_;__________X-Test"),
            ("a\u202eb", "a_b"),
            ("🏡" * 50, "🏡" * 39),
        ):
            controller.view = replace(_View(), title=title, summary="Kurz")
            for ext, variant, suffix in (
                ("pdf", "full", ".pdf"),
                ("pdf", "summary", " - Zusammenfassung.pdf"),
                ("docx", "full", ".docx"),
                ("docx", "summary", " - Zusammenfassung.docx"),
            ):
                response = await client.get(f"/api/transcripts/t-1/export/{ext}?locale=de&variant={variant}")
                assert response.status == 200
                disposition = response.headers["Content-Disposition"]
                assert disposition.isascii() and "\r" not in disposition and "\n" not in disposition
                plain, encoded = disposition.split("; filename*=UTF-8''")
                fallback = plain.removeprefix('attachment; filename="').removesuffix('"')
                name = unquote(encoded)
                assert name == stem + suffix
                for candidate in (name, fallback):
                    assert not ntpath.isreserved(candidate)
                    assert ntpath.basename(candidate) == candidate
                    assert len(candidate.encode("utf-8")) <= 180
                if title in {"Budget 1.2", "Budget 12", "C++", "C#"}:
                    assert fallback == name
        controller.view = replace(_View(), title="")
        response = await client.get("/api/transcripts/t-1/export/pdf")
        assert 'filename="Transcript.pdf"' in response.headers["Content-Disposition"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_unrepresentable_pdf_is_rejected_without_leaking_text_and_only_for_rendered_sections():
    from src.web_api import _TranscriptDocumentRenderer
    from src.web_api_helpers import _DocumentExportGate

    controller = _StubController()
    controller.view = replace(_View(), content="[0:00] Łukasz: Hallo 李.", summary="Plain summary")
    client = await _client(controller, renderer=_TranscriptDocumentRenderer(_DocumentExportGate()))
    try:
        base = "/api/transcripts/t-1/export/"
        response = await client.get(base + "pdf?locale=de")
        assert response.status == 422 and "Content-Disposition" not in response.headers
        payload = await response.json()
        assert payload["code"] == "pdf_unsupported_characters" and "DOCX" in payload["message"]
        assert "Łukasz" not in await response.text() and "李" not in await response.text()
        assert (await client.get(base + "pdf?variant=summary")).status == 200
        assert (await client.get(base + "docx")).status == 200

        controller.view = replace(_View(), content="", summary="<p>&#26446;</p>", summary_format="html")
        summary = await client.get(base + "pdf?variant=summary")
        assert summary.status == 422 and (await summary.json())["alternative"] == "copy_summary"
        assert (await client.get(base + "docx?variant=summary")).status == 200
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
async def test_document_export_returns_structured_input_and_handles_summary_only_or_missing():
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
            "filenameStem": "Q3 _review__notes",
        }

        controller.view = replace(_View(), content="", summary="## Heading")
        summary_only = await client.get("/api/transcripts/t-1/export/document")
        assert summary_only.status == 200
        payload = await summary_only.json()
        assert payload["content"] == "" and payload["summaryFormat"] == "markdown"

        controller.view = replace(_View(), content="", summary="")
        assert (await client.get("/api/transcripts/t-1/export/document")).status == 400

        controller.view = None
        assert (await client.get("/api/transcripts/t-1/export/document")).status == 404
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


def test_controller_and_renderer_adapters_match_transcript_ports(assert_protocol_contract):
    from src.web_api import ScriberWebController, _TranscriptDocumentRenderer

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
    assert_protocol_contract(
        TranscriptDocumentRendererPort,
        _TranscriptDocumentRenderer,
        methods={"render"},
        returns={"render": tuple[bytes, str, str]},
    )
