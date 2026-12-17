"""Outlook calendar routes exercised without web_api.create_app.

These need no controller at all -- the domain depends on the calendar
collaborator directly, so a stub calendar is the whole fixture.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.app_keys import APP_HTTP_SESSION
from src.api.outlook_calendar_routes import OutlookCalendarPort, register_outlook_calendar_routes


class _StubCalendar:
    def __init__(self) -> None:
        self.authorization_pending = False
        self.sync_error: Exception | None = None
        self.complete_error: Exception | None = None
        self.begin_error: Exception | None = None
        self.disconnect_error: Exception | None = None
        self.events_error: Exception | None = None
        self.recorded_errors: list[str] = []
        self.completed: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.begin_calls: list[bool] = []
        self.event_queries: list[dict[str, str]] = []
        self.synced = 0
        self.selected_calendars: list[str] = []

    async def status(self) -> dict[str, Any]:
        return {"connected": True}

    def begin_connect(self, *, open_browser: bool = True) -> dict[str, Any]:
        if self.begin_error is not None:
            raise self.begin_error
        self.begin_calls.append(open_browser)
        return {"authorizationUrl": "https://login.example/auth"}

    def cancel_connect(self, state: str) -> None:
        self.cancelled.append(state)

    async def complete_connect(self, state: str, code: str) -> None:
        if self.complete_error is not None:
            raise self.complete_error
        self.completed.append((state, code))

    async def sync(self, session: Any) -> int:
        if self.sync_error is not None:
            raise self.sync_error
        self.synced += 1
        return 3

    async def select_calendar(self, calendar_id: str) -> None:
        if not calendar_id:
            raise ValueError("Choose an available Outlook calendar.")
        self.selected_calendars.append(calendar_id)

    async def disconnect(self) -> None:
        if self.disconnect_error is not None:
            raise self.disconnect_error

    def record_sync_error(self, error_type: str) -> None:
        self.recorded_errors.append(error_type)

    def events_for_day(self, **kwargs: str) -> dict[str, Any]:
        if self.events_error is not None:
            raise self.events_error
        self.event_queries.append(dict(kwargs))
        return {"events": []}


async def _client(calendar: _StubCalendar) -> TestClient:
    app = web.Application()
    register_outlook_calendar_routes(app, get_calendar=lambda: calendar)
    app[APP_HTTP_SESSION] = object()
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_calendar_adapter_matches_the_route_port(assert_protocol_contract):
    from src.outlook_calendar import OutlookCalendarService

    assert_protocol_contract(
        OutlookCalendarPort,
        OutlookCalendarService,
        methods={
            "status",
            "begin_connect",
            "cancel_connect",
            "complete_connect",
            "sync",
            "select_calendar",
            "disconnect",
            "record_sync_error",
            "events_for_day",
        },
        properties={"authorization_pending"},
    )


@pytest.mark.asyncio
async def test_status_connect_select_sync_and_disconnect_contracts():
    calendar = _StubCalendar()
    client = await _client(calendar)
    try:
        status = await (await client.get("/api/calendar/outlook/status")).json()
        assert status["connected"] is True and status["apiVersion"]

        assert (await client.post("/api/calendar/outlook/connect")).status == 202
        assert (await client.post("/api/calendar/outlook/connect", json={"openBrowser": False})).status == 202
        assert (await client.post("/api/calendar/outlook/connect", json=["nope"])).status == 202
        assert calendar.begin_calls == [True, False, True]

        calendar.begin_error = ValueError("a sign-in is already pending")
        conflict = await client.post("/api/calendar/outlook/connect")
        assert conflict.status == 409 and (await conflict.json())["message"] == "a sign-in is already pending"

        synced = await (await client.post("/api/calendar/outlook/sync")).json()
        assert synced["changed"] == 3 and synced["connected"] is True

        selected = await client.post("/api/calendar/outlook/calendar", json={"calendarId": "primary"})
        assert selected.status == 200 and (await selected.json())["connected"] is True
        assert (await client.post("/api/calendar/outlook/calendar", json={})).status == 400
        assert calendar.selected_calendars == ["primary"]

        assert (await (await client.delete("/api/calendar/outlook")).json())["disconnected"] is True
        calendar.disconnect_error = ValueError("nothing connected")
        assert (await client.delete("/api/calendar/outlook")).status == 409
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_callback_answers_html_keeps_connection_on_sync_error_and_redacts_secrets():
    calendar = _StubCalendar()
    client = await _client(calendar)
    try:
        ok = await client.get("/api/calendar/outlook/callback", params={"state": "s1", "code": "c1"})
        assert ok.status == 200 and ok.content_type == "text/html" and "connected" in (await ok.text()).lower()

        cancelled = await client.get("/api/calendar/outlook/callback", params={"error": "access_denied", "state": "s2"})
        assert cancelled.status == 400 and cancelled.content_type == "text/html"

        calendar.sync_error = TimeoutError()
        sync_warn = await client.get("/api/calendar/outlook/callback", params={"state": "s3", "code": "c3"})
        assert sync_warn.status == 200 and "Sync now" in await sync_warn.text()

        calendar.sync_error = None
        calendar.complete_error = RuntimeError("client_secret=hunter2 rejected")
        failed = await client.get("/api/calendar/outlook/callback", params={"state": "s4", "code": "c4"})
        body = await failed.text()
        assert failed.status == 400 and "hunter2" not in body and "try again" in body.lower()
    finally:
        await client.close()

    assert calendar.completed == [("s1", "c1"), ("s3", "c3")]
    assert calendar.cancelled == ["s2"]
    assert calendar.recorded_errors == ["TimeoutError"]


@pytest.mark.asyncio
async def test_sync_failures_record_error_and_redact_provider_details():
    calendar = _StubCalendar()
    client = await _client(calendar)
    try:
        for error, expected_status in (
            (ValueError("not connected"), 409),
            (TimeoutError(), 504),
            (RuntimeError("https://graph.microsoft.com/v1.0/me?token=abc"), 502),
        ):
            calendar.sync_error = error
            response = await client.post("/api/calendar/outlook/sync")
            assert response.status == expected_status, f"{type(error).__name__}"
            msg = (await response.json())["message"]
            assert msg and "token=abc" not in msg, f"{type(error).__name__}"
    finally:
        await client.close()

    assert calendar.recorded_errors == ["ValueError", "TimeoutError", "RuntimeError"]


@pytest.mark.asyncio
async def test_events_route_enforces_pending_signin_passes_window_and_maps_invalid_window():
    calendar = _StubCalendar()
    client = await _client(calendar)
    try:
        calendar.authorization_pending = True
        pending = await client.get("/api/calendar/outlook/events")
        assert pending.status == 409 and "sign-in" in (await pending.json())["message"]
        assert calendar.event_queries == []

        calendar.authorization_pending = False
        ok = await client.get(
            "/api/calendar/outlook/events",
            params={"date": "2026-08-14", "timeZone": "Europe/Berlin", "start": "08:00", "end": "18:00"},
        )
        assert ok.status == 200
        assert calendar.event_queries == [
            {
                "day_value": "2026-08-14",
                "time_zone_name": "Europe/Berlin",
                "start_value": "08:00",
                "end_value": "18:00",
            }
        ]

        calendar.events_error = ValueError("start must precede end")
        bad = await client.get("/api/calendar/outlook/events")
        assert bad.status == 400 and (await bad.json())["message"] == "start must precede end"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_route_cancel_connect_and_record_sync_error_run_off_event_loop_thread():
    import threading

    loop_thread_id = threading.get_ident()
    cancel_threads: list[int] = []
    record_error_threads: list[int] = []

    class _ThreadTrackingCalendar(_StubCalendar):
        def cancel_connect(self, state: str) -> None:
            cancel_threads.append(threading.get_ident())
            super().cancel_connect(state)

        def record_sync_error(self, error_type: str) -> None:
            record_error_threads.append(threading.get_ident())
            super().record_sync_error(error_type)

    calendar = _ThreadTrackingCalendar()
    client = await _client(calendar)
    try:
        cancelled = await client.get("/api/calendar/outlook/callback", params={"error": "access_denied", "state": "s1"})
        assert cancelled.status == 400

        calendar.sync_error = TimeoutError()
        callback_warn = await client.get("/api/calendar/outlook/callback", params={"state": "s2", "code": "c2"})
        assert callback_warn.status == 200

        for error, expected_status in (
            (ValueError("not connected"), 409),
            (TimeoutError(), 504),
            (RuntimeError("graph 500"), 502),
        ):
            calendar.sync_error = error
            response = await client.post("/api/calendar/outlook/sync")
            assert response.status == expected_status
    finally:
        await client.close()

    assert len(cancel_threads) == 1
    assert loop_thread_id not in cancel_threads
    assert len(record_error_threads) == 4
    assert loop_thread_id not in record_error_threads
