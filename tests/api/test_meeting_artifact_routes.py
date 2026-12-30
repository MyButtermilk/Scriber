"""Meeting playback and sharing artifacts through their public HTTP seam."""

from __future__ import annotations

from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.meeting_artifact_routes import (
    MeetingArtifactDeps,
    MeetingArtifactStorePort,
    MeetingDocumentRenderCommand,
    MeetingDocumentRendererPort,
    register_meeting_artifact_routes,
)


class _InMemoryMeetingArtifactStore:
    def __init__(self, detail: dict[str, Any]) -> None:
        self._detail = detail

    def get(self, meeting_id: str) -> dict[str, Any]:
        assert meeting_id == self._detail["id"]
        return dict(self._detail)

    def detail(
        self,
        meeting_id: str,
        *,
        revision: str = "canonical",
    ) -> dict[str, Any]:
        assert meeting_id == self._detail["id"]
        assert revision == "canonical"
        return dict(self._detail)


class _StubRenderer:
    async def render(
        self,
        command: MeetingDocumentRenderCommand,
    ) -> tuple[bytes, str, str]:
        del command
        return b"rendered", "application/pdf", "pdf"


@pytest.mark.asyncio
async def test_playback_reads_only_the_public_storage_and_store_boundary(tmp_path: Path) -> None:
    meeting_id = "meeting-1"
    playback = tmp_path / "meetings" / meeting_id / "final" / "playback.opus"
    playback.parent.mkdir(parents=True)
    playback.write_bytes(b"OggS-meeting-playback")
    store = _InMemoryMeetingArtifactStore({"id": meeting_id, "title": "Artifact"})
    app = web.Application()
    register_meeting_artifact_routes(
        app,
        deps=lambda: MeetingArtifactDeps(
            store=store,
            storage_root=tmp_path,
            renderer=_StubRenderer(),
            fallback_language="en",
        ),
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get(
            f"/api/meetings/{meeting_id}/audio",
            headers={"Range": "bytes=5-11"},
        )
        assert response.status == 206
        assert await response.read() == b"meeting"
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.headers["Accept-Ranges"] == "bytes"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_exports_and_email_share_one_request_resolved_artifact_boundary(tmp_path: Path) -> None:
    meeting_id = "meeting-1"
    detail = {
        "id": meeting_id,
        "title": "Artifact Overview",
        "language": "en",
        "createdAt": "2026-08-15T08:00:00Z",
        "startedAt": "2026-08-15T08:00:00Z",
        "endedAt": "2026-08-15T08:01:00Z",
        "segments": [
            {
                "id": "segment-1",
                "revision": "canonical",
                "speakerLabel": "Speaker 1",
                "startMs": 0,
                "endMs": 1_000,
                "text": "Durable artifact content",
            }
        ],
        "notes": [],
        "actionItems": [],
        "participants": [],
    }
    rendered: list[str] = []

    class Renderer:
        async def render(
            self,
            command: MeetingDocumentRenderCommand,
        ) -> tuple[bytes, str, str]:
            rendered.append(command.export_format)
            return b"%PDF-artifact", "application/pdf", "pdf"

    provider_calls = 0

    def deps() -> MeetingArtifactDeps:
        nonlocal provider_calls
        provider_calls += 1
        return MeetingArtifactDeps(
            store=_InMemoryMeetingArtifactStore(detail),
            storage_root=tmp_path,
            renderer=Renderer(),
            fallback_language="en",
        )

    app = web.Application()
    register_meeting_artifact_routes(app, deps=deps)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        exported = await client.get(f"/api/meetings/{meeting_id}/export/json")
        assert exported.status == 200
        assert (await exported.json())["segments"][0]["text"] == "Durable artifact content"
        assert "Artifact Overview.json" in exported.headers["Content-Disposition"]

        pdf = await client.get(f"/api/meetings/{meeting_id}/export/pdf")
        assert pdf.status == 200
        assert await pdf.read() == b"%PDF-artifact"

        document = await client.get(f"/api/meetings/{meeting_id}/export/document")
        assert document.status == 200
        assert document.headers["Cache-Control"] == "private, no-store"
        assert "Content-Disposition" not in document.headers
        model = await document.json()
        assert model["apiVersion"] == "1"
        assert model["kind"] == "meeting"
        assert model["filename"] == "Artifact Overview.pdf"
        assert model["segments"] == [
            {
                "start": "0:00",
                "end": "0:01",
                "speaker": "Speaker 1",
                "text": "Durable artifact content",
                "estimated": False,
            }
        ]
        assert rendered == ["pdf"]

        preview = await client.get(f"/api/meetings/{meeting_id}/email-preview")
        assert preview.status == 200
        assert (await preview.json())["apiVersion"] == "1"

        email = await client.get(f"/api/meetings/{meeting_id}/export-email?attachment=md")
        assert email.status == 200
        assert email.headers["Content-Type"].startswith("message/rfc822")
        message = BytesParser(policy=policy.default).parsebytes(await email.read())
        attachments = list(message.iter_attachments())
        assert len(attachments) == 1
        assert "Durable artifact content" in attachments[0].get_content()
    finally:
        await client.close()

    assert rendered == ["pdf"]
    assert provider_calls == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("as_attachment", [False, True])
async def test_meeting_pdf_and_email_refuse_lossy_output_but_docx_keeps_names(tmp_path: Path, as_attachment: bool):
    from src.web_api import _MeetingArtifactDocumentRenderer
    from src.web_api_helpers import _DocumentExportGate

    detail = {
        "id": "test",
        "title": "Weekly",
        "language": "en",
        "segments": [{"id": "s1", "speakerLabel": "Łukasz", "text": "Hallo 李.", "startMs": 0, "endMs": 1000}],
    }
    deps = MeetingArtifactDeps(
        store=_InMemoryMeetingArtifactStore(detail),
        storage_root=tmp_path,
        renderer=_MeetingArtifactDocumentRenderer(_DocumentExportGate()),
        fallback_language="en",
    )
    app = web.Application()
    register_meeting_artifact_routes(app, deps=lambda: deps)
    path = "/api/meetings/test/" + ("export-email?attachment=" if as_attachment else "export/")
    async with TestClient(TestServer(app)) as client:
        pdf = await client.get(path + "pdf")
        assert pdf.status == 422 and "Content-Disposition" not in pdf.headers
        error = await pdf.json()
        assert error["code"] == "pdf_unsupported_characters" and "DOCX" in error["message"]
        assert "Łukasz" not in await pdf.text() and "李" not in await pdf.text()
        docx = await client.get(path + "docx")
        assert docx.status == 200
        data = await docx.read()
        if as_attachment:
            message = BytesParser(policy=policy.default).parsebytes(data)
            (part,) = message.iter_attachments()
            assert part.get_filename() == "Weekly.docx"
            data = part.get_payload(decode=True)
        with ZipFile(BytesIO(data)) as archive:
            text = "".join(ElementTree.fromstring(archive.read("word/document.xml")).itertext())
        assert "Łukasz" in text and "Hallo 李." in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Budget 1.2", "Budget 12"),
        ("C++", "C#"),
        ("Gespräch über Rücklagen", "Gesprch ber Rcklagen"),
        ("李伟", "Łódź"),
        ("Teil " + "x" * 60 + " 1", "Teil " + "x" * 60 + " 2"),
    ],
)
async def test_every_meeting_download_keeps_distinct_titles_apart(tmp_path: Path, first: str, second: str) -> None:
    playback = tmp_path / "meetings" / "test" / "final" / "playback.opus"
    playback.parent.mkdir(parents=True)
    playback.write_bytes(b"OggS")
    detail = {"id": "test", "language": "en", "segments": []}
    app = web.Application()
    register_meeting_artifact_routes(
        app,
        deps=lambda: MeetingArtifactDeps(
            store=_InMemoryMeetingArtifactStore(detail),
            storage_root=tmp_path,
            renderer=_StubRenderer(),
            fallback_language="en",
        ),
    )
    async with TestClient(TestServer(app)) as client:
        for title in (first, second):
            detail["title"] = title
            for path, name in {
                "export/md": f"{title}.md",
                "export/pdf": f"{title}.pdf",
                "export/audio": f"{title} - audio.opus",
                "export-email?attachment=pdf": f"{title} - email draft.eml",
            }.items():
                response = await client.get(f"/api/meetings/test/{path}")
                assert response.status == 200
                assert unquote(response.headers["Content-Disposition"].split("UTF-8''")[1]) == name
            message = BytesParser(policy=policy.default).parsebytes(await response.read())
            (part,) = message.iter_attachments()
            assert part.get_filename() == f"{title}.pdf"
            document = await client.get("/api/meetings/test/export/document")
            assert (await document.json())["filename"] == f"{title}.pdf"


@pytest.mark.asyncio
async def test_meeting_file_names_stay_valid_on_windows(tmp_path: Path) -> None:
    detail = {"id": "test", "language": "en", "segments": []}
    app = web.Application()
    register_meeting_artifact_routes(
        app,
        deps=lambda: MeetingArtifactDeps(
            store=_InMemoryMeetingArtifactStore(detail),
            storage_root=tmp_path,
            renderer=_StubRenderer(),
            fallback_language="en",
        ),
    )
    async with TestClient(TestServer(app)) as client:
        for title, name in {
            'Q1: "Plan" / Ziel?': "Q1_ _Plan_ _ Ziel_.md",
            "CON": "_CON.md",
            " ... ": "meeting.md",
        }.items():
            detail["title"] = title
            response = await client.get("/api/meetings/test/export/md")
            assert unquote(response.headers["Content-Disposition"].split("UTF-8''")[1]) == name


def test_store_adapter_matches_the_meeting_artifact_port(assert_protocol_contract) -> None:
    from src.data.meeting_store import MeetingStore

    assert_protocol_contract(
        MeetingArtifactStorePort,
        MeetingStore,
        methods={"detail", "get"},
        returns={"detail": dict[str, Any], "get": dict[str, Any]},
    )


def test_renderer_adapter_matches_the_meeting_artifact_port(assert_protocol_contract) -> None:
    from src.web_api import _MeetingArtifactDocumentRenderer

    assert_protocol_contract(
        MeetingDocumentRendererPort,
        _MeetingArtifactDocumentRenderer,
        methods={"render"},
        returns={"render": tuple[bytes, str, str]},
    )


def test_create_app_wires_artifacts_to_the_domain_module() -> None:
    from src.web_api import ScriberWebController, create_app

    expected = {
        ("GET", "/api/meetings/{id}/audio"),
        ("GET", "/api/meetings/{id}/audio/{source}"),
        ("GET", "/api/meetings/{id}/email-preview"),
        ("GET", "/api/meetings/{id}/export-email"),
        ("GET", "/api/meetings/{id}/export/{format}"),
    }
    app = create_app(object.__new__(ScriberWebController))
    handlers = {
        (route.method, route.resource.canonical): route.handler.__module__
        for route in app.router.routes()
        if (route.method, route.resource.canonical) in expected
    }

    assert handlers == {item: "src.api.meeting_artifact_routes" for item in expected}
