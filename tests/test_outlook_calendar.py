from __future__ import annotations

import asyncio
import base64
import hashlib
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import UTC
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlparse

import pytest

from src import database
from src.outlook_calendar import (
    REAUTHORIZATION_REQUIRED_ERROR,
    SCOPES,
    OutlookCalendarService,
    OutlookReauthorizationRequired,
    _delta_window_needs_reseed,
    _graph_datetime_utc,
    _GraphUnauthorized,
    _normalize_public_client_id,
    create_pkce_pair,
)


@pytest.fixture()
def service(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "outlook.db")
    database.init_database()
    calls = []

    def shell_call(command, payload, **_kwargs):
        calls.append((command, payload))
        if command == "outlookCredentialStatus":
            return {"success": True, "payload": {"credentialStored": True}}
        return {"success": True, "payload": {"accessToken": "short-lived", "expiresIn": 3600}}

    value = OutlookCalendarService(shell_call, "11111111-1111-1111-1111-111111111111")
    yield value, calls
    database._close_all_connections()


def test_pkce_pair_uses_s256_compatible_entropy():
    verifier, challenge = create_pkce_pair()
    assert 43 <= len(verifier) <= 128
    assert 43 <= len(challenge) <= 128
    assert (
        challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    )
    assert "=" not in verifier + challenge


def test_public_client_id_requires_a_non_nil_canonical_guid():
    assert _normalize_public_client_id("11111111-1111-4111-8111-111111111111") == (
        "11111111-1111-4111-8111-111111111111"
    )
    assert _normalize_public_client_id("AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA") == (
        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    )
    for invalid in (
        "",
        "not-a-guid",
        "{11111111-1111-4111-8111-111111111111}",
        "11111111111141118111111111111111",
        "00000000-0000-0000-0000-000000000000",
    ):
        assert _normalize_public_client_id(invalid) == ""


def test_existing_calendar_cache_migrates_calendar_source_column(monkeypatch, tmp_path):
    database._close_all_connections()
    path = tmp_path / "legacy-outlook.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE outlook_calendar_events (
                   id TEXT PRIMARY KEY,
                   subject TEXT NOT NULL DEFAULT '',
                   start_at TEXT NOT NULL,
                   end_at TEXT NOT NULL,
                   organizer_json TEXT NOT NULL DEFAULT '{}',
                   attendees_json TEXT NOT NULL DEFAULT '[]',
                   join_url TEXT NOT NULL DEFAULT '',
                   location TEXT NOT NULL DEFAULT '',
                   is_all_day INTEGER NOT NULL DEFAULT 0,
                   is_cancelled INTEGER NOT NULL DEFAULT 0,
                   etag TEXT NOT NULL DEFAULT '',
                   synced_at TEXT NOT NULL DEFAULT '',
                   updated_at TEXT NOT NULL
               )"""
        )
    monkeypatch.setattr(database, "_DB_PATH", path)

    OutlookCalendarService(lambda *_args, **_kwargs: {}, "")

    columns = {row["name"] for row in database._get_connection().execute("PRAGMA table_info(outlook_calendar_events)")}
    assert "calendar_id" in columns
    state_columns = {
        row["name"] for row in database._get_connection().execute("PRAGMA table_info(outlook_calendar_state)")
    }
    assert {"calendars_json", "selected_calendar_id"} <= state_columns
    indexes = {row["name"] for row in database._get_connection().execute("PRAGMA index_list(outlook_calendar_events)")}
    assert "idx_outlook_events_calendar" in indexes
    database._close_all_connections()


def test_account_identity_preserves_mail_and_upn_aliases():
    assert OutlookCalendarService._account_payload(
        {
            "displayName": "Guest User",
            "mail": "guest@external.example",
            "userPrincipalName": "guest_external.example#ext#@tenant.example",
        }
    ) == {
        "name": "Guest User",
        "address": "guest@external.example",
        "aliases": [
            "guest@external.example",
            "guest_external.example#ext#@tenant.example",
        ],
    }


def test_system_browser_redirect_uses_registered_localhost_path(service, monkeypatch):
    calendar, _calls = service
    monkeypatch.setenv("SCRIBER_WEB_PORT", "49152")

    assert calendar.redirect_uri() == ("http://localhost:49152/api/calendar/outlook/callback")


@pytest.mark.asyncio
async def test_public_desktop_flow_requests_only_approved_scopes_and_exchanges_in_shell(service):
    calendar, calls = service
    started = calendar.begin_connect(open_browser=False)
    query = parse_qs(urlparse(started["authorizationUrl"]).query)
    assert query["scope"] == [SCOPES]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [calendar.redirect_uri()]

    await calendar.complete_connect(query["state"][0], "authorization-code")
    command, payload = calls[-1]
    assert command == "outlookAuthorizationCodeExchange"
    assert payload["code"] == "authorization-code"
    assert 43 <= len(payload["codeVerifier"]) <= 128
    assert "refreshToken" not in payload


@pytest.mark.asyncio
async def test_status_reads_credential_state_without_exposing_tokens(service):
    calendar, _calls = service
    status = await calendar.status()
    assert status["configured"] is True
    assert status["connected"] is True
    assert status["reauthRequired"] is False
    assert status["scopes"] == [
        "User.Read",
        "Calendars.Read",
        "Calendars.Read.Shared",
        "offline_access",
    ]
    assert "accessToken" not in status
    assert "refreshToken" not in status


@pytest.mark.asyncio
async def test_invalid_grant_requires_reauthorization_without_deleting_cached_events(monkeypatch, tmp_path):
    from datetime import datetime, timedelta

    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "outlook-reauth.db")
    database.init_database()

    def shell_call(command, _payload, **_kwargs):
        if command == "outlookCredentialStatus":
            # Credential Manager can still contain a token after Microsoft has
            # revoked it, which is the misleading state this contract fixes.
            return {"success": True, "payload": {"credentialStored": True}}
        if command == "outlookTokenAcquire":
            return {
                "success": False,
                "errorCode": "outlookTokenAcquireFailed",
                "fallbackReason": ("Outlook token endpoint rejected the request (invalid_grant)"),
            }
        raise AssertionError(command)

    calendar = OutlookCalendarService(shell_call, "11111111-1111-1111-1111-111111111111")
    now = datetime.now(UTC)
    with database._get_connection() as conn:
        conn.execute(
            "UPDATE outlook_calendar_state SET last_sync_at=?,account_json=? WHERE id=1",
            (
                now.isoformat(),
                '{"name":"Alex","address":"alex@example.com"}',
            ),
        )
        conn.execute(
            """INSERT INTO outlook_calendar_events
               (id,subject,start_at,end_at,updated_at) VALUES (?,?,?,?,?)""",
            (
                "cached-event",
                "Cached planning",
                (now + timedelta(minutes=5)).isoformat(),
                (now + timedelta(hours=1)).isoformat(),
                now.isoformat(),
            ),
        )
        conn.commit()

    with pytest.raises(OutlookReauthorizationRequired, match="Reconnect Outlook"):
        await calendar.acquire_access_token()

    status = await calendar.status()
    assert status["connected"] is False
    assert status["reauthRequired"] is True
    assert status["lastError"] == REAUTHORIZATION_REQUIRED_ERROR
    assert "invalid_grant" not in status["lastError"]
    assert status["account"]["address"] == "alex@example.com"
    assert status["nextEvent"]["id"] == "cached-event"
    assert database._get_connection().execute("SELECT COUNT(*) FROM outlook_calendar_events").fetchone()[0] == 1
    database._close_all_connections()


@pytest.mark.asyncio
async def test_two_graph_unauthorized_responses_require_reauthorization(service, monkeypatch):
    calendar, _calls = service
    attempts = 0

    async def always_unauthorized(_session, _token, *, force_reseed=False):
        nonlocal attempts
        attempts += 1
        raise _GraphUnauthorized()

    monkeypatch.setattr(calendar, "_sync_with_token", always_unauthorized)

    with pytest.raises(OutlookReauthorizationRequired):
        await calendar.sync(object())

    assert attempts == 2
    status = await calendar.status()
    assert status["connected"] is False
    assert status["reauthRequired"] is True
    assert status["lastError"] == REAUTHORIZATION_REQUIRED_ERROR


@pytest.mark.asyncio
async def test_cancelled_reconnect_does_not_restore_a_false_connected_state(service):
    calendar, _calls = service
    calendar.record_sync_error(REAUTHORIZATION_REQUIRED_ERROR)
    authorization = calendar.begin_connect(open_browser=False)
    state = parse_qs(urlparse(authorization["authorizationUrl"]).query)["state"][0]

    calendar.cancel_connect(state)

    status = await calendar.status()
    assert status["connected"] is False
    assert status["reauthRequired"] is True
    assert status["lastError"] == REAUTHORIZATION_REQUIRED_ERROR


def test_graph_datetime_is_stored_as_offset_aware_utc():
    assert _graph_datetime_utc({"dateTime": "2026-10-25T01:30:00", "timeZone": "UTC"}) == "2026-10-25T01:30:00+00:00"
    assert (
        _graph_datetime_utc({"dateTime": "2026-10-25T02:30:00+01:00", "timeZone": "UTC"}) == "2026-10-25T01:30:00+00:00"
    )
    assert (
        _graph_datetime_utc({"dateTime": "2026-07-12T09:00:00", "timeZone": "W. Europe Standard Time"})
        == "2026-07-12T07:00:00+00:00"
    )
    assert (
        _graph_datetime_utc({"dateTime": "2026-01-12T09:00:00", "timeZone": "W. Europe Standard Time"})
        == "2026-01-12T08:00:00+00:00"
    )
    assert (
        _graph_datetime_utc({"dateTime": "2026-10-25T09:00:00", "timeZone": "W. Europe Standard Time"})
        == "2026-10-25T08:00:00+00:00"
    )
    assert _graph_datetime_utc({"dateTime": "2026-10-25T01:30:00", "timeZone": "Unknown Windows Zone"}) == ""


def test_delta_window_reseeds_before_the_forward_horizon_expires():
    from datetime import datetime, timedelta

    now = datetime(2026, 7, 12, tzinfo=UTC)
    assert _delta_window_needs_reseed("", now)
    assert _delta_window_needs_reseed((now + timedelta(days=6)).isoformat(), now)
    assert not _delta_window_needs_reseed((now + timedelta(days=8)).isoformat(), now)


@pytest.mark.asyncio
async def test_disconnect_preserves_local_state_when_shell_deletion_fails(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "outlook-delete.db")
    database.init_database()

    def shell_call(command, _payload, **_kwargs):
        if command == "outlookCredentialDelete":
            return {"success": False, "fallbackReason": "credentialDeleteFailed"}
        return {"success": True, "payload": {"credentialStored": True}}

    calendar = OutlookCalendarService(shell_call, "client-id")
    calendar._access_token = "still-valid"
    with database._get_connection() as conn:
        conn.execute(
            "INSERT INTO outlook_calendar_events(id,start_at,end_at,updated_at) VALUES (?,?,?,?)",
            ("event-1", "2026-07-12T10:00:00+00:00", "2026-07-12T11:00:00+00:00", "now"),
        )
        conn.commit()

    with pytest.raises(ValueError, match="credentialDeleteFailed"):
        await calendar.disconnect()

    assert calendar._access_token == "still-valid"
    assert database._get_connection().execute("SELECT COUNT(*) FROM outlook_calendar_events").fetchone()[0] == 1
    database._close_all_connections()


@pytest.mark.asyncio
async def test_disconnect_is_idempotent_and_clears_all_local_account_state(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "outlook-disconnect.db")
    database.init_database()
    credential_stored = True
    calls: list[str] = []

    def shell_call(command, _payload, **_kwargs):
        nonlocal credential_stored
        calls.append(command)
        if command == "outlookCredentialDelete":
            credential_stored = False
            return {
                "success": True,
                "payload": {"deleted": True, "credentialStored": False},
            }
        if command == "outlookCredentialStatus":
            return {
                "success": True,
                "payload": {"credentialStored": credential_stored},
            }
        raise AssertionError(command)

    calendar = OutlookCalendarService(shell_call, "11111111-1111-1111-1111-111111111111")
    calendar._access_token = "access-token"
    calendar._access_token_expires_at = 99_999_999.0
    calendar.begin_connect(open_browser=False)
    with database._get_connection() as conn:
        conn.execute(
            """UPDATE outlook_calendar_state SET delta_link=?,window_start=?,
               window_end=?,last_sync_at=?,last_error=?,account_json=? WHERE id=1""",
            (
                "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=old",
                "2026-07-01T00:00:00+00:00",
                "2026-08-01T00:00:00+00:00",
                "2026-07-14T08:00:00+00:00",
                "OldError",
                '{"name":"Alex","address":"alex@example.com"}',
            ),
        )
        conn.execute(
            """INSERT INTO outlook_calendar_events
               (id,start_at,end_at,updated_at) VALUES (?,?,?,?)""",
            (
                "event-1",
                "2026-07-14T10:00:00+00:00",
                "2026-07-14T11:00:00+00:00",
                "now",
            ),
        )
        conn.commit()

    # Repeating disconnect is intentionally safe: Windows Credential Manager
    # deletion is idempotent and local state remains empty.
    await calendar.disconnect()
    await calendar.disconnect()

    assert calls.count("outlookCredentialDelete") == 2
    assert calendar._access_token == ""
    assert calendar._access_token_expires_at == 0.0
    assert calendar.authorization_pending is False
    conn = database._get_connection()
    assert conn.execute("SELECT COUNT(*) FROM outlook_calendar_events").fetchone()[0] == 0
    state = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
    assert state["delta_link"] == ""
    assert state["window_start"] == ""
    assert state["window_end"] == ""
    assert state["last_sync_at"] == ""
    assert state["last_error"] == ""
    assert state["account_json"] == "{}"
    status = await calendar.status()
    assert status["connected"] is False
    assert status["account"] is None
    assert status["nextEvent"] is None
    assert (
        calendar.events_for_day(
            day_value="2026-07-14",
            time_zone_name="Europe/Berlin",
            start_value="2026-07-13T22:00:00Z",
            end_value="2026-07-14T22:00:00Z",
        )["items"]
        == []
    )
    database._close_all_connections()


@pytest.mark.asyncio
async def test_callback_waiting_for_mutation_lane_revalidates_canceled_state(service):
    calendar, calls = service
    started = calendar.begin_connect(open_browser=False)
    state = parse_qs(urlparse(started["authorizationUrl"]).query)["state"][0]

    async with calendar._mutation_lock:
        completion = asyncio.create_task(calendar.complete_connect(state, "authorization-code"))
        await asyncio.sleep(0)
        calendar.cancel_connect(state)

    with pytest.raises(ValueError, match="invalid or expired"):
        await completion
    assert all(command != "outlookAuthorizationCodeExchange" for command, _ in calls)


@pytest.mark.asyncio
async def test_cancel_during_shell_exchange_deletes_the_stale_new_credential(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "outlook-cancel-race.db")
    database.init_database()
    exchange_entered = threading.Event()
    exchange_release = threading.Event()
    credential_stored = False
    calls: list[str] = []

    def shell_call(command, _payload, **_kwargs):
        nonlocal credential_stored
        calls.append(command)
        if command == "outlookAuthorizationCodeExchange":
            credential_stored = True
            exchange_entered.set()
            assert exchange_release.wait(timeout=15.0)
            return {
                "success": True,
                "payload": {"accessToken": "stale-token", "expiresIn": 3600},
            }
        if command == "outlookCredentialDelete":
            credential_stored = False
            return {
                "success": True,
                "payload": {"deleted": True, "credentialStored": False},
            }
        raise AssertionError(command)

    calendar = OutlookCalendarService(shell_call, "11111111-1111-1111-1111-111111111111")
    started = calendar.begin_connect(open_browser=False)
    state = parse_qs(urlparse(started["authorizationUrl"]).query)["state"][0]
    completion = asyncio.create_task(calendar.complete_connect(state, "authorization-code"))
    assert await asyncio.to_thread(exchange_entered.wait, 5.0)
    calendar.cancel_connect(state)
    exchange_release.set()

    with pytest.raises(ValueError, match="invalid or expired"):
        await completion
    assert calls == ["outlookAuthorizationCodeExchange", "outlookCredentialDelete"]
    assert credential_stored is False
    assert calendar._access_token == ""
    assert calendar.authorization_pending is False
    database._close_all_connections()


@pytest.mark.asyncio
async def test_repeated_connect_reopens_one_authorization_state(service):
    calendar, _calls = service
    first = calendar.begin_connect(open_browser=False)
    second = calendar.begin_connect(open_browser=False)
    first_state = parse_qs(urlparse(first["authorizationUrl"]).query)["state"][0]
    second_state = parse_qs(urlparse(second["authorizationUrl"]).query)["state"][0]
    assert first_state == second_state
    assert first["reused"] is False
    assert second["reused"] is True
    assert second["authorizationUrl"] == first["authorizationUrl"]
    assert (await calendar.status())["authorizationPending"] is True

    await calendar.complete_connect(first_state, "authorization-code")
    assert (await calendar.status())["authorizationPending"] is False


@pytest.mark.asyncio
async def test_pending_authorization_hides_previous_account_and_events(service):
    calendar, _calls = service
    with database._get_connection() as conn:
        conn.execute(
            "UPDATE outlook_calendar_state SET last_sync_at=?,account_json=? WHERE id=1",
            ("2026-07-12T08:00:00+00:00", '{"name":"Old","address":"old@example.com"}'),
        )
        conn.execute(
            "INSERT INTO outlook_calendar_events(id,start_at,end_at,updated_at) VALUES (?,?,?,?)",
            ("old", "2026-07-12T09:00:00+00:00", "2026-07-12T10:00:00+00:00", "now"),
        )
        conn.commit()

    calendar.begin_connect(open_browser=False)
    status = await calendar.status()
    assert status["authorizationPending"] is True
    assert status["account"] is None
    assert status["calendars"] == []
    assert status["selectedCalendarId"] == ""
    assert status["nextEvent"] is None
    assert status["lastSyncAt"] == ""
    assert calendar.current_event() is None
    assert calendar.event_snapshot("old") is None
    with pytest.raises(ValueError, match="Finish the Outlook sign-in"):
        calendar.events_for_day()


class _CalendarSyncSession:
    """Synthetic Graph responses exercising the real HTTP status and pagination handling."""

    def __init__(self, *additional_ids):
        self.paths = []
        self.urls = []
        self.pages = {
            "/me": {"mail": "owner@example.test"},
            "/me/calendarView/delta": {
                "value": [],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=new",
            },
            "/me/calendars": {
                "value": [
                    {"id": "primary", "isDefaultCalendar": True},
                    *({"id": key, "isDefaultCalendar": False} for key in additional_ids),
                ]
            },
        }

    @asynccontextmanager
    async def get(self, url, **_kwargs):
        path = urlparse(url).path.removeprefix("/v1.0")
        self.paths.append(path)
        self.urls.append(url)
        page = self.pages[url] if url in self.pages else self.pages[path]
        if isinstance(page, BaseException):
            raise page

        async def json():
            assert isinstance(page, dict)
            return page

        yield SimpleNamespace(status=page if isinstance(page, int) else 200, json=json)


@pytest.mark.asyncio
async def test_expired_delta_window_reseeds_and_reconciles_cache(service):
    from datetime import datetime, timedelta

    calendar, _calls = service
    now = datetime.now(UTC)
    with database._get_connection() as conn:
        conn.execute(
            "UPDATE outlook_calendar_state SET delta_link=?,window_end=? WHERE id=1",
            (
                "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=old",
                (now - timedelta(days=1)).isoformat(),
            ),
        )
        conn.execute(
            "INSERT INTO outlook_calendar_events(id,start_at,end_at,updated_at) VALUES (?,?,?,?)",
            ("stale", now.isoformat(), (now + timedelta(hours=1)).isoformat(), now.isoformat()),
        )
        conn.commit()

    event_start = now + timedelta(days=20)
    payload = {
        "value": [
            {
                "id": "future",
                "subject": "Future planning",
                "start": {"dateTime": event_start.replace(tzinfo=None).isoformat(), "timeZone": "UTC"},
                "end": {
                    "dateTime": (event_start + timedelta(hours=1)).replace(tzinfo=None).isoformat(),
                    "timeZone": "UTC",
                },
            }
        ],
        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=new",
    }

    session = _CalendarSyncSession()
    session.pages["/me/calendarView/delta"] = payload
    assert await calendar.sync(session) == 1
    assert len(session.urls) == 3
    delta_url = next(url for url in session.urls if "/calendarView/delta?" in url)
    assert "$deltatoken=old" not in delta_url
    assert "startDateTime=" in delta_url
    assert "%24select=" not in delta_url
    rows = (
        database._get_connection()
        .execute("SELECT id,start_at,end_at FROM outlook_calendar_events ORDER BY id")
        .fetchall()
    )
    assert [row["id"] for row in rows] == ["future"]
    assert rows[0]["start_at"].endswith("+00:00")


@pytest.mark.asyncio
async def test_regular_syncs_request_a_new_window_before_the_first_one_ends(service, monkeypatch):
    from datetime import datetime, timedelta

    calendar, _calls = service
    clock = {"now": datetime(2026, 11, 1, 8, tzinfo=UTC)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"].astimezone(tz)

    monkeypatch.setattr("src.outlook_calendar.datetime", Clock)
    seeds = []

    async def graph_json(_session, url, _token, **_kwargs):
        if "/calendarView/delta?" not in url:
            return {"value": [], "displayName": "Alex Example", "mail": "alex@example.com"}
        if "startDateTime=" in url:
            seeds.append(clock["now"])
        return {
            "value": [],
            "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=current",
        }

    monkeypatch.setattr(calendar, "_graph_json", graph_json)
    for _day in range(45):
        await calendar._sync_with_token(object(), "token")
        clock["now"] += timedelta(days=1)

    assert len(seeds) == 2
    assert (seeds[1] - seeds[0]).days == 23  # A week before the 30 day window ends.


@pytest.mark.asyncio
async def test_sync_defaults_to_primary_calendar_and_can_select_another_calendar(service):
    from datetime import datetime, timedelta

    calendar, _calls = service
    now = datetime.now(UTC)
    meeting_start = now + timedelta(minutes=10)

    def graph_time(instant):
        return {"dateTime": instant.replace(tzinfo=None).isoformat(), "timeZone": "UTC"}

    session = _CalendarSyncSession("team-calendar")
    primary, team = session.pages["/me/calendars"]["value"]
    primary.update(name="Calendar", owner={"name": "Owner", "address": "owner@example.test"})
    team.update(name="Team calendar", owner={"name": "Team", "address": "team@example.test"})
    session.pages["/me/calendarView/delta"]["value"] = [
        {
            "id": "absence",
            "subject": "Manuela Urlaub",
            "start": graph_time(now - timedelta(days=1)),
            "end": graph_time(now + timedelta(days=1)),
        }
    ]
    session.pages["/me/calendars/team-calendar/calendarView"] = {
        "value": [
            {
                "id": "real-meeting",
                "subject": "Freigabe Ergebnisse für Seco",
                "start": graph_time(meeting_start),
                "end": graph_time(meeting_start + timedelta(hours=1)),
            }
        ]
    }
    assert await calendar.sync(session) == 2
    meeting_day = meeting_start.date()
    query = {
        "day_value": meeting_day.isoformat(),
        "time_zone_name": "UTC",
        "start_value": datetime.combine(meeting_day, datetime.min.time(), tzinfo=UTC).isoformat(),
        "end_value": datetime.combine(meeting_day + timedelta(days=1), datetime.min.time(), tzinfo=UTC).isoformat(),
    }
    payload = calendar.events_for_day(**query)
    assert payload["items"] == []

    status = await calendar.status()
    assert status["selectedCalendarId"] == "primary"
    assert [item["name"] for item in status["calendars"]] == ["Calendar", "Team calendar"]
    assert status["nextEvent"] is None

    await calendar.select_calendar("team-calendar")
    payload = calendar.events_for_day(**query)
    assert [item["subject"] for item in payload["items"]] == ["Freigabe Ergebnisse für Seco"]
    selected_status = await calendar.status()
    assert selected_status["nextEvent"]["subject"] == "Freigabe Ergebnisse für Seco"
    assert calendar.current_event()["subject"] == "Freigabe Ergebnisse für Seco"
    assert any("/me/calendars/team-calendar/calendarView?" in url for url in session.urls)

    with pytest.raises(ValueError, match="available Outlook calendar"):
        await calendar.select_calendar("foreign-calendar")


def _graph_event(event_id, attendee="guest@example.test"):
    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    return {
        "id": event_id,
        "subject": event_id,
        "start": {"dateTime": (now - timedelta(minutes=5)).isoformat()},
        "end": {"dateTime": (now + timedelta(minutes=30)).isoformat()},
        "attendees": [{"emailAddress": {"address": attendee}}],
    }


@pytest.mark.asyncio
async def test_inaccessible_shared_calendar_does_not_block_primary_sync(service):
    calendar, _calls = service
    session = _CalendarSyncSession("shared", "deleted")
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("personal")]
    session.pages["/me/calendars/shared/calendarView"] = 403
    session.pages["/me/calendars/deleted/calendarView"] = 404

    assert await calendar.sync(session) == 1
    assert calendar.current_event()["id"] == "personal"
    status = await calendar.status()
    assert status["lastSyncAt"] and not status["lastError"]
    assert status["connected"] and not status["reauthRequired"]
    assert status["selectedCalendarId"] == "primary"
    assert [item["id"] for item in status["calendars"]] == ["primary"]


@pytest.mark.asyncio
async def test_partial_sync_advances_delta_keeps_healthy_selection_and_retries_lost_share(service):
    calendar, _calls = service
    session = _CalendarSyncSession("team", "shared")
    team = "/me/calendars/team/calendarView"
    shared = "/me/calendars/shared/calendarView"
    session.pages[team] = {"value": [_graph_event("cached")]}
    session.pages[shared] = 403
    assert await calendar.sync(session) == 1
    await calendar.select_calendar("team")
    cached_id = calendar.current_event()["id"]

    # Accept only the cursor committed by the preceding partial sync.
    cursor = session.pages.pop("/me/calendarView/delta")["@odata.deltaLink"]
    next_cursor = "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=later"
    session.pages[cursor] = {"value": [], "@odata.deltaLink": next_cursor}
    session.pages[team] = {"value": []}
    assert await calendar.sync(session) == 0
    assert (await calendar.status())["selectedCalendarId"] == "team"
    assert calendar.event_snapshot(cached_id) is None

    del session.pages[cursor]
    session.pages[next_cursor] = {"value": [], "@odata.deltaLink": next_cursor}
    session.pages[shared] = {"value": [_graph_event("restored")]}
    assert await calendar.sync(session) == 1
    assert (await calendar.status())["selectedCalendarId"] == "team"
    await calendar.select_calendar("shared")
    assert calendar.current_event()["subject"] == "restored"


@pytest.mark.asyncio
async def test_lost_selection_never_defaults_to_an_unrelated_share_when_primary_is_unlisted(service):
    calendar, _calls = service
    session = _CalendarSyncSession("shared", "other")
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("personal")]
    session.pages["/me/calendars/shared/calendarView"] = {"value": [_graph_event("selected")]}
    session.pages["/me/calendars/other/calendarView"] = {"value": [_graph_event("unrelated")]}
    await calendar.sync(session)
    await calendar.select_calendar("shared")

    primary = session.pages["/me/calendars"]["value"].pop(0)
    session.pages["/me/calendars/shared/calendarView"] = 403
    await calendar.sync(session)
    assert calendar.current_event()["id"] == "personal"
    status = await calendar.status()
    fallback = status["selectedCalendarId"]
    assert fallback and [option["id"] for option in status["calendars"] if option["isDefault"]] == [fallback]
    await calendar.select_calendar("other")
    assert calendar.current_event()["subject"] == "unrelated"
    await calendar.select_calendar(fallback)
    assert calendar.current_event()["id"] == "personal"
    assert [event["id"] for event in calendar.events_for_day()["items"]] == ["personal"]
    session.pages["/me/calendars"]["value"].append(primary)
    await calendar.sync(session)
    assert (await calendar.status())["selectedCalendarId"] == "primary"
    assert all(quote(fallback, safe="") not in url for url in session.urls)


@pytest.mark.asyncio
async def test_existing_cache_without_primary_metadata_allows_offline_return_to_personal_calendar(service):
    calendar, _calls = service
    session = _CalendarSyncSession("team")
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("personal")]
    session.pages["/me/calendars/team/calendarView"] = {"value": [_graph_event("team-event")]}
    await calendar.sync(session)
    with database._get_connection() as conn:
        conn.execute(
            """UPDATE outlook_calendar_state SET selected_calendar_id='',
               calendars_json='[{"id":"team","name":"Team","isDefault":false}]'"""
        )
    restarted = OutlookCalendarService(calendar.shell_call, calendar.client_id)
    status = await restarted.status()
    fallback = status["selectedCalendarId"]
    assert fallback and any(item["isDefault"] and item["id"] == fallback for item in status["calendars"])
    await restarted.select_calendar("team")
    assert restarted.current_event()["subject"] == "team-event"
    await restarted.select_calendar(fallback)
    assert restarted.current_event()["id"] == "personal"


@pytest.mark.asyncio
async def test_shared_calendar_lost_on_page_two_retires_cache_but_preserves_frozen_meeting(service):
    from src.data.meeting_store import MeetingCreate, MeetingStore
    from src.meeting_export import meeting_email_recipients

    calendar, _calls = service
    session = _CalendarSyncSession("shared", "team")
    shared = "/me/calendars/shared/calendarView"
    team = "/me/calendars/team/calendarView"
    session.pages[shared] = {"value": [_graph_event("old")]}
    session.pages[team] = {"value": []}
    assert await calendar.sync(session) == 1
    await calendar.select_calendar("shared")
    event_id = calendar.current_event()["id"]
    frozen = calendar.event_snapshot(event_id)
    meetings = MeetingStore()
    meetings.initialize(speaker_library_enabled=False)
    meeting = meetings.create(MeetingCreate(title="Saved", capture_metadata={"calendarEvent": frozen}))

    next_page = f"https://graph.microsoft.com/v1.0{shared}?$skiptoken=more"
    session.pages[shared] = {
        "value": [_graph_event("old", "changed@example.test"), _graph_event("partial")],
        "@odata.nextLink": next_page,
    }
    session.pages[next_page] = 403
    session.pages[team] = {"value": [_graph_event("team-event")]}
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("personal")]
    assert await calendar.sync(session) == 2
    status = await calendar.status()
    assert [item["id"] for item in status["calendars"]] == ["primary", "team"]
    assert status["selectedCalendarId"] == "primary"
    assert status["nextEvent"]["id"] == "personal"
    assert [event["id"] for event in calendar.events_for_day()["items"]] == ["personal"]
    assert calendar.event_snapshot(event_id) is None
    assert calendar.event_snapshot(calendar._calendar_event_storage_id("shared", "partial")) is None
    with pytest.raises(ValueError, match="available Outlook calendar"):
        await calendar.select_calendar("shared")

    await calendar.select_calendar("team")
    assert calendar.current_event()["subject"] == "team-event"
    saved = meetings.get(meeting["id"])
    assert saved["captureMetadata"]["calendarEvent"] == frozen
    assert meeting_email_recipients(saved) == [{"name": "", "address": "guest@example.test"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "response"),
    [
        ("/me", 403),
        ("/me", {}),
        ("/me", {"mail": ["owner@example.test"], "userPrincipalName": "invalid"}),
        ("/me/calendarView/delta", 404),
        ("/me/calendarView/delta", {"@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta"}),
        (
            "/me/calendarView/delta",
            {
                "value": [{"subject": "no id"}],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=invalid",
            },
        ),
        ("/me/calendars", 403),
        ("/me/calendars", {}),
        ("/me/calendars", {"value": [{"name": "no id", "isDefaultCalendar": False}]}),
        ("/me/calendars", {"value": [None]}),
        ("/me/calendars", {"value": [{"id": 123, "isDefaultCalendar": False}]}),
        ("/me/calendars", {"value": [], "@odata.nextLink": None}),
        ("/me/calendars/team/calendarView", 410),
        ("/me/calendars/team/calendarView", 429),
        ("/me/calendars/team/calendarView", 503),
        ("/me/calendars/team/calendarView", TimeoutError()),
        ("/me/calendars/team/calendarView", asyncio.CancelledError()),
        ("/me/calendars/team/calendarView", {}),
        ("/me/calendars/team/calendarView", {"value": {}}),
        ("/me/calendars/team/calendarView", {"value": [None]}),
        ("/me/calendars/team/calendarView", {"value": [{"id": "  "}]}),
        ("/me/calendars/team/calendarView", {"value": [], "@odata.nextLink": False}),
        ("/me/calendars/team/calendarView", {"value": [], "@odata.nextLink": "https://invalid.example/next"}),
        *(
            (
                "/me/calendars/team/calendarView",
                {"value": [], "@odata.nextLink": f"{root}/me/calendars/team/calendarView?$skiptoken=user"},
            )
            for root in (
                "https://login@graph.microsoft.com/v1.0",
                "https://graph.microsoft.com:8443/v1.0",
                "http://graph.microsoft.com/v1.0",
            )
        ),
    ],
)
async def test_global_or_transient_calendar_failure_preserves_entire_previous_sync(service, path, response):
    calendar, _calls = service
    session = _CalendarSyncSession("shared", "team")
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("mine", "owner@example.test")]
    session.pages["/me/calendars/shared/calendarView"] = {"value": [_graph_event("cached")]}
    session.pages["/me/calendars/team/calendarView"] = {"value": []}
    await calendar.sync(session)
    await calendar.select_calendar("shared")
    conn = database._get_connection()
    previous = conn.execute("SELECT * FROM outlook_calendar_state").fetchone()
    previous_rows = conn.execute("SELECT * FROM outlook_calendar_events ORDER BY id").fetchall()
    cached = calendar.current_event()

    session.pages["/me/calendarView/delta"] = {
        "value": [_graph_event("uncommitted")],
        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=later",
    }
    session.pages["/me/calendars/shared/calendarView"] = 403
    session.pages[path] = response
    with pytest.raises(type(response) if isinstance(response, BaseException) else ValueError):
        await calendar.sync(session)
    assert session.paths[-1] == path
    assert conn.execute("SELECT * FROM outlook_calendar_state").fetchone() == previous
    assert conn.execute("SELECT * FROM outlook_calendar_events ORDER BY id").fetchall() == previous_rows
    assert calendar.current_event() == cached
    assert calendar.event_snapshot("uncommitted") is None
    assert calendar.event_snapshot("mine")["participants"][0]["isCurrentUser"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        {"start": {}},
        {"start": {"dateTime": 20000101}},
        {"start": {"dateTime": "2026-01-01T10:00:00Z", "timeZone": 42}},
        {"start": {"dateTime": "0001-01-01T01:00:00+02:00"}},
        {"end": {"dateTime": "not-a-date"}},
        {"attendees": 42},
        {"attendees": [None]},
        {"attendees": [{"emailAddress": 42}]},
        {"attendees": [{"emailAddress": {"address": ["guest@example.test"]}}]},
        {"attendees": [{"emailAddress": {"address": "guest@example.test"}, "status": 42}]},
        {"organizer": 42},
        {"organizer": {"emailAddress": 42}},
        {"isCancelled": "false"},
        {"@removed": False},
    ],
)
async def test_invalid_shared_event_after_access_denial_keeps_previous_attendees_and_cursor(service, broken):
    calendar, _calls = service
    session = _CalendarSyncSession("lost", "team")
    team = "/me/calendars/team/calendarView"
    session.pages["/me/calendars/lost/calendarView"] = 403
    session.pages[team] = {"value": [_graph_event("cached")]}
    await calendar.sync(session)
    await calendar.select_calendar("team")
    cached = calendar.current_event()
    before = await calendar.status()
    session.pages["/me/calendarView/delta"] = {
        "value": [_graph_event("uncommitted")],
        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=advanced",
    }
    session.pages[team] = {"value": [{**_graph_event("cached", "changed@example.test"), **broken}]}
    with pytest.raises(ValueError):
        await calendar.sync(session)
    assert await calendar.status() == before
    assert calendar.current_event() == cached
    assert calendar.event_snapshot("uncommitted") is None


@pytest.mark.asyncio
async def test_legacy_malformed_attendees_cannot_break_calendar_reads(service):
    calendar, _calls = service
    session = _CalendarSyncSession()
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("saved")]
    await calendar.sync(session)
    with database._get_connection() as conn:
        conn.execute("UPDATE outlook_calendar_events SET attendees_json='42'")
    assert (await calendar.status())["nextEvent"]["participants"] == []
    assert calendar.events_for_day()["items"][0]["participants"] == []
    assert calendar.event_snapshot("saved")["participants"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "field", "target"),
    [
        ("/me/calendars", "@odata.nextLink", "/me"),
        ("/me/calendars/team/calendarView", "@odata.nextLink", "/me"),
        ("/me/calendars/team/calendarView", "@odata.nextLink", "/me/calendars/Team/calendarView"),
        ("/me/calendars/team/calendarView", "@odata.nextLink", "/me/calendars/other/calendarView"),
        ("/me/calendars/team/calendarView", "@odata.nextLink", "/users/another/calendars/team/calendarView"),
        (
            "/me/calendars/team/calendarView",
            "@odata.nextLink",
            "/users/owner%40example.test/calendars/team/calendarView",
        ),
        ("/me/calendarView/delta", "@odata.nextLink", "/me/calendars"),
        ("/me/calendarView/delta", "@odata.deltaLink", "/me/calendars/team/calendarView"),
    ],
)
async def test_continuations_cannot_switch_graph_resource(service, source, field, target):
    calendar, _calls = service
    session = _CalendarSyncSession("team")
    session.pages["/me"]["userPrincipalName"] = "different-upn@example.test"
    session.pages["/me/calendars/team/calendarView"] = {"value": [_graph_event("cached")]}
    await calendar.sync(session)
    await calendar.select_calendar("team")
    before = await calendar.status()
    foreign = f"https://graph.microsoft.com/v1.0{target}?$skiptoken=wrong"
    session.pages[source][field] = foreign
    session.pages[foreign] = 403
    with pytest.raises(ValueError):
        await calendar.sync(session)
    assert foreign not in session.urls
    assert await calendar.status() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "view"),
    [
        ("me", "calendars/Team%2bid%2fAb==/calendarview"),
        ("users/signed-in", "calendars/Team%2Bid%2FAb%3D%3D/calendarView"),
        ("users('signed-in')", "calendars('Team%2Bid%2FAb%3D%3D')/calendarView"),
        ("users/owner%40example.test", "calendars/Team%2Bid%2FAb%3D%3D/calendarView"),
    ],
)
async def test_graph_odata_pagination_keeps_encoded_calendar_id_and_terminal_delta(service, owner, view):
    calendar, _calls = service
    team_id = "Team+id/Ab=="
    session = _CalendarSyncSession(team_id)
    session.pages["/me"] = {"id": "signed-in", "mail": None, "userPrincipalName": "owner@example.test"}
    root = "https://graph.microsoft.com/v1.0"
    delta_next = f"{root}/{owner}/calendarView/microsoft.graph.delta?%24skiptoken=next"
    cursor = f"{root}/{owner}/calendarView/microsoft.graph.delta()?$deltatoken=final"
    session.pages["/me/calendarView/delta"] = {"value": [], "@odata.nextLink": delta_next}
    session.pages[delta_next] = {"value": [_graph_event("mine", "owner@example.test")], "@odata.deltaLink": cursor}
    team_path = f"/me/calendars/{quote(team_id, safe='')}/calendarView"
    more = f"https://GRAPH.microsoft.com:443/v1.0/{owner}/{view}?$skiptoken=team"
    session.pages[team_path] = {"value": [_graph_event("team")], "@odata.nextLink": more}
    session.pages[more] = {"value": [_graph_event("team", "updated@example.test")]}
    await calendar.sync(session)
    assert calendar.event_snapshot("mine")["participants"][0]["isCurrentUser"]
    await calendar.select_calendar(team_id)
    assert calendar.current_event()["participants"][0]["address"] == "updated@example.test"
    session.pages[cursor] = {"value": [], "@odata.deltaLink": cursor}
    await calendar.sync(session)
    assert cursor in session.urls


@pytest.mark.asyncio
async def test_stored_delta_link_must_still_belong_to_the_connected_account(service):
    calendar, _calls = service
    session = _CalendarSyncSession()
    session.pages["/me"]["id"] = "signed-in"
    await calendar.sync(session)
    wrong = "https://graph.microsoft.com/v1.0/users/foreign/calendarView/delta?$deltatoken=other"
    session.pages[wrong] = 403
    with database._get_connection() as conn:
        conn.execute("UPDATE outlook_calendar_state SET delta_link=?", (wrong,))
    with pytest.raises(ValueError):
        await calendar.sync(session)
    assert wrong not in session.urls


@pytest.mark.asyncio
async def test_delta_cursor_from_an_intermediate_page_cannot_authorize_incomplete_sync(service):
    calendar, _calls = service
    session = _CalendarSyncSession()
    more = "https://graph.microsoft.com/v1.0/me/calendarView/delta?$skiptoken=next"
    session.pages["/me/calendarView/delta"]["@odata.nextLink"] = more
    session.pages[more] = {"value": [_graph_event("partial")]}
    with pytest.raises(ValueError):
        await calendar.sync(session)
    assert not (await calendar.status())["lastSyncAt"]
    assert calendar.event_snapshot("partial") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("removal", [{"isCancelled": True}, {"@removed": {"reason": "deleted"}}])
async def test_later_removal_retires_earlier_active_rows_from_both_calendars(service, removal):
    calendar, _calls = service
    session = _CalendarSyncSession("team")
    team = "/me/calendars/team/calendarView"
    delta = "/me/calendarView/delta"
    session.pages[delta]["value"] = [_graph_event("same")]
    session.pages[team] = {"value": [_graph_event("same")]}
    await calendar.sync(session)
    await calendar.select_calendar("team")
    team_event_id = calendar.current_event()["id"]
    for path in (team, delta):
        more = f"https://graph.microsoft.com/v1.0{path}?$skiptoken=more"
        session.pages[path]["@odata.nextLink"] = more
        session.pages[more] = {"value": [{"id": "same", **removal}]}
        if path == delta:
            session.pages[more]["@odata.deltaLink"] = session.pages[delta].pop("@odata.deltaLink")
    await calendar.sync(session)
    assert calendar.current_event() is None
    assert calendar.event_snapshot("same") is None
    assert calendar.event_snapshot(team_event_id) is None


@pytest.mark.asyncio
async def test_shared_calendar_unauthorized_still_retries_then_requires_reauthorization(service):
    calendar, calls = service
    session = _CalendarSyncSession("shared")
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("uncommitted")]
    session.pages["/me/calendars/shared/calendarView"] = 401
    with pytest.raises(OutlookReauthorizationRequired):
        await calendar.sync(session)
    assert [command for command, _ in calls] == ["outlookTokenAcquire", "outlookTokenAcquire"]
    assert (await calendar.status())["reauthRequired"] is True
    assert calendar.event_snapshot("uncommitted") is None


@pytest.mark.asyncio
async def test_queued_refresh_cannot_clear_reauthorization_before_successful_reconnect(service):
    calendar, calls = service
    session = _CalendarSyncSession()
    session.pages["/me/calendarView/delta"]["value"] = [_graph_event("saved")]
    await calendar.sync(session)
    get = session.get
    started, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    @asynccontextmanager
    async def unauthorized_then_healthy(url, **kwargs):
        nonlocal attempts
        if urlparse(url).path == "/v1.0/me":
            attempts += 1
            started.set()
            await release.wait()
            session.pages["/me"] = 401 if attempts <= 2 else {"mail": "owner@example.test"}
        async with get(url, **kwargs) as result:
            yield result

    session.get = unauthorized_then_healthy
    first = asyncio.create_task(calendar.sync(session))
    await asyncio.wait_for(started.wait(), 2)
    queued = asyncio.create_task(calendar.sync(session))
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, queued, return_exceptions=True)
    assert all(isinstance(result, OutlookReauthorizationRequired) for result in results)
    assert attempts == 2
    assert [command for command, _ in calls].count("outlookTokenAcquire") == 2
    calendar.record_sync_error("TimeoutError")
    restarted = OutlookCalendarService(calendar.shell_call, calendar.client_id)
    with pytest.raises(OutlookReauthorizationRequired):
        await restarted.sync(session)
    assert attempts == 2 and (await restarted.status())["reauthRequired"]
    assert restarted.current_event()["id"] == "saved"

    flow = restarted.begin_connect(open_browser=False)
    state = parse_qs(urlparse(flow["authorizationUrl"]).query)["state"][0]
    await restarted.complete_connect(state, "synthetic-code")
    assert await restarted.sync(session) == 1
    assert attempts == 3 and not (await restarted.status())["reauthRequired"]


@pytest.mark.asyncio
async def test_new_authorization_clears_old_account_calendar_before_first_sync(service):
    calendar, _calls = service
    with database._get_connection() as conn:
        conn.execute(
            """INSERT INTO outlook_calendar_events
               (id,start_at,end_at,updated_at) VALUES (?,?,?,?)""",
            ("old-account-event", "2026-07-12T10:00:00+00:00", "2026-07-12T11:00:00+00:00", "now"),
        )
        conn.execute(
            """UPDATE outlook_calendar_state SET delta_link=?,window_start=?,
               window_end=?,last_error=?,account_json=? WHERE id=1""",
            (
                "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=old",
                "2026-07-01T00:00:00+00:00",
                "2026-08-01T00:00:00+00:00",
                REAUTHORIZATION_REQUIRED_ERROR,
                '{"name":"Old User","address":"old@example.com"}',
            ),
        )
        conn.commit()

    started = calendar.begin_connect(open_browser=False)
    state = parse_qs(urlparse(started["authorizationUrl"]).query)["state"][0]
    await calendar.complete_connect(state, "authorization-code")

    conn = database._get_connection()
    assert conn.execute("SELECT COUNT(*) FROM outlook_calendar_events").fetchone()[0] == 0
    reset = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
    assert reset["delta_link"] == ""
    assert reset["last_error"] == ""
    assert reset["account_json"] == "{}"
    status = await calendar.status()
    assert status["connected"] is True
    assert status["reauthRequired"] is False


def test_day_events_preserve_attendee_context_and_signed_in_identity(service):
    calendar, _calls = service
    with database._get_connection() as conn:
        conn.execute(
            "UPDATE outlook_calendar_state SET last_sync_at=?,account_json=? WHERE id=1",
            (
                "2026-07-12T08:00:00+00:00",
                '{"name":"Alex Example","address":"alex@example.com"}',
            ),
        )
        conn.execute(
            """INSERT INTO outlook_calendar_events
               (id,subject,start_at,end_at,organizer_json,attendees_json,join_url,
                location,is_all_day,is_cancelled,etag,synced_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "event-berlin",
                "Daily planning",
                "2026-07-11T22:30:00+00:00",
                "2026-07-11T23:30:00+00:00",
                '{"emailAddress":{"name":"Organizer","address":"owner@example.com"}}',
                """[
                  {"emailAddress":{"name":"Alex Example","address":"alex@example.com"},
                   "type":"required","status":{"response":"accepted"}},
                  {"emailAddress":{"name":"Board room","address":"room@example.com"},
                   "type":"resource","status":{"response":"accepted"}},
                  {"emailAddress":{"name":"No thanks","address":"declined@example.com"},
                   "type":"optional","status":{"response":"declined"}}
                ]""",
                "https://teams.example/join",
                "Online",
                0,
                0,
                'W/"etag-1"',
                "2026-07-12T08:00:00+00:00",
                "2026-07-12T07:55:00+00:00",
            ),
        )
        conn.commit()

    payload = calendar.events_for_day(
        day_value="2026-07-12",
        time_zone_name="Europe/Berlin",
        start_value="2026-07-11T22:00:00.000Z",
        end_value="2026-07-12T22:00:00.000Z",
    )
    assert payload["date"] == "2026-07-12"
    assert payload["timeZone"] == "Europe/Berlin"
    assert payload["account"] == {
        "name": "Alex Example",
        "address": "alex@example.com",
    }
    assert len(payload["items"]) == 1
    event = payload["items"][0]
    assert event["etag"] == 'W/"etag-1"'
    assert event["organizer"]["address"] == "owner@example.com"
    assert event["currentUser"]["participantId"]
    assert event["participants"][0]["isCurrentUser"] is True
    assert event["participants"][1]["type"] == "resource"
    assert event["participants"][2]["response"] == "declined"
    assert all(item["participantId"] for item in event["participants"])


def test_day_events_filter_absence_notices_without_hiding_real_meetings(service):
    calendar, _calls = service
    with database._get_connection() as conn:
        conn.executemany(
            """INSERT INTO outlook_calendar_events
               (id,subject,start_at,end_at,is_all_day,updated_at)
               VALUES (?,?,?,?,?,?)""",
            [
                (
                    "sick-leave",
                    "Klaus Krank bis 11.09.",
                    "2026-08-01T00:00:00+00:00",
                    "2026-09-12T00:00:00+00:00",
                    1,
                    "2026-08-17T12:00:00+00:00",
                ),
                (
                    "vacation",
                    "Markus Burgardt URLAUB 04. - 21.08.2026",
                    "2026-08-04T00:00:00+00:00",
                    "2026-08-22T00:00:00+00:00",
                    1,
                    "2026-08-17T12:00:00+00:00",
                ),
                (
                    "real-meeting",
                    "Freigabe Ergebnisse für Seco",
                    "2026-08-17T13:00:00+00:00",
                    "2026-08-17T14:00:00+00:00",
                    0,
                    "2026-08-17T12:00:00+00:00",
                ),
            ],
        )
        conn.commit()

    payload = calendar.events_for_day(
        day_value="2026-08-17",
        time_zone_name="Europe/Berlin",
        start_value="2026-08-16T22:00:00Z",
        end_value="2026-08-17T22:00:00Z",
    )

    assert [item["subject"] for item in payload["items"]] == ["Freigabe Ergebnisse für Seco"]


def test_day_events_reject_invalid_date_and_timezone(service):
    calendar, _calls = service
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        calendar.events_for_day(
            day_value="12.07.2026",
            time_zone_name="Europe/Berlin",
            start_value="2026-07-11T22:00:00Z",
            end_value="2026-07-12T22:00:00Z",
        )
    with pytest.raises(ValueError, match="timeZone"):
        calendar.events_for_day(
            day_value="2026-07-12",
            time_zone_name="bad zone!",
            start_value="2026-07-11T22:00:00Z",
            end_value="2026-07-12T22:00:00Z",
        )


def test_browser_supplied_day_boundaries_preserve_dst_without_tzdata(service):
    calendar, _calls = service
    day, zone, start, end = calendar._resolve_day_window(
        "2026-03-29",
        "Europe/Berlin",
        "2026-03-28T23:00:00Z",
        "2026-03-29T22:00:00Z",
    )
    assert day.isoformat() == "2026-03-29"
    assert zone == "Europe/Berlin"
    assert (end - start).total_seconds() == 23 * 60 * 60


def test_current_event_prefers_active_then_upcoming_then_recent_over_all_day(service):
    from datetime import datetime, timedelta

    calendar, _calls = service
    now = datetime.now(UTC)
    rows = [
        (
            "all-day",
            now - timedelta(hours=8),
            now + timedelta(hours=8),
            1,
        ),
        (
            "recently-ended",
            now - timedelta(minutes=45),
            now - timedelta(minutes=5),
            0,
        ),
        (
            "upcoming",
            now + timedelta(minutes=5),
            now + timedelta(minutes=35),
            0,
        ),
        (
            "active",
            now - timedelta(minutes=5),
            now + timedelta(minutes=25),
            0,
        ),
    ]
    with database._get_connection() as conn:
        conn.executemany(
            """INSERT INTO outlook_calendar_events
               (id,subject,start_at,end_at,is_all_day,updated_at)
               VALUES (?,?,?,?,?,?)""",
            [
                (event_id, event_id, start.isoformat(), end.isoformat(), all_day, now.isoformat())
                for event_id, start, end, all_day in rows
            ],
        )
        conn.commit()

    assert calendar.current_event()["id"] == "active"
    with database._get_connection() as conn:
        conn.execute("DELETE FROM outlook_calendar_events WHERE id='active'")
        conn.commit()
    assert calendar.current_event()["id"] == "upcoming"
    with database._get_connection() as conn:
        conn.execute("DELETE FROM outlook_calendar_events WHERE id='upcoming'")
        conn.commit()
    assert calendar.current_event()["id"] == "recently-ended"
    with database._get_connection() as conn:
        conn.execute("DELETE FROM outlook_calendar_events WHERE id='recently-ended'")
        conn.commit()
    assert calendar.current_event()["id"] == "all-day"


@pytest.mark.asyncio
async def test_absence_notices_are_not_current_next_or_selectable_events(service):
    from datetime import datetime, timedelta

    calendar, _calls = service
    now = datetime.now(UTC)
    with database._get_connection() as conn:
        conn.executemany(
            """INSERT INTO outlook_calendar_events
               (id,subject,start_at,end_at,is_all_day,updated_at)
               VALUES (?,?,?,?,?,?)""",
            [
                (
                    "absence",
                    "Alex Krank",
                    (now - timedelta(minutes=5)).isoformat(),
                    (now + timedelta(hours=2)).isoformat(),
                    0,
                    now.isoformat(),
                ),
                (
                    "real-meeting",
                    "Kundenbesprechung",
                    (now + timedelta(minutes=5)).isoformat(),
                    (now + timedelta(minutes=35)).isoformat(),
                    0,
                    now.isoformat(),
                ),
            ],
        )
        conn.commit()

    assert calendar.current_event()["id"] == "real-meeting"
    assert (await calendar.status())["nextEvent"]["id"] == "real-meeting"
    assert calendar.event_snapshot("absence") is None


@pytest.mark.asyncio
async def test_async_outlook_methods_execute_sqlite_off_event_loop_thread(service, monkeypatch):
    from datetime import datetime, timedelta

    calendar, _calls = service
    loop_thread_id = threading.get_ident()
    observed_threads: list[int] = []
    real_get_connection = database._get_connection

    def tracked_get_connection():
        observed_threads.append(threading.get_ident())
        return real_get_connection()

    monkeypatch.setattr(database, "_get_connection", tracked_get_connection)

    now = datetime.now(UTC)

    async def fake_graph_json(_session, url, _token, *, delta_request=False):
        if "/me?" in url:
            return {"displayName": "Alex", "mail": "alex@example.com"}
        if delta_request:
            return {
                "value": [
                    {
                        "id": "evt-offloop",
                        "subject": "Worker Thread Sync",
                        "start": {"dateTime": (now + timedelta(minutes=10)).isoformat(), "timeZone": "UTC"},
                        "end": {"dateTime": (now + timedelta(minutes=40)).isoformat(), "timeZone": "UTC"},
                    }
                ],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=offloop",
            }
        if "/me/calendars?" in url:
            return {
                "value": [
                    {"id": "primary-cal", "name": "Calendar", "isDefaultCalendar": True},
                    {"id": "team-cal", "name": "Team", "isDefaultCalendar": False},
                ]
            }
        return {"value": []}

    monkeypatch.setattr(calendar, "_graph_json", fake_graph_json)

    # 1. complete_connect
    started = calendar.begin_connect(open_browser=False)
    state = parse_qs(urlparse(started["authorizationUrl"]).query)["state"][0]
    observed_threads.clear()
    await calendar.complete_connect(state, "auth-code")
    assert observed_threads and loop_thread_id not in observed_threads

    # 2. sync (both state read and transactional write)
    observed_threads.clear()
    assert await calendar.sync(object()) == 1
    assert len(observed_threads) >= 2 and loop_thread_id not in observed_threads

    # 3. status
    observed_threads.clear()
    status = await calendar.status()
    assert status["nextEvent"]["id"] == "evt-offloop"
    assert observed_threads and loop_thread_id not in observed_threads

    # 4. select_calendar
    observed_threads.clear()
    await calendar.select_calendar("team-cal")
    assert observed_threads and loop_thread_id not in observed_threads

    # 5. _reauthorization_required via acquire_access_token
    calendar._access_token = ""
    calendar._access_token_expires_at = 0.0
    original_shell_call = calendar.shell_call

    def revoked_shell_call(command, payload, **kwargs):
        if command == "outlookTokenAcquire":
            return {"success": False, "fallbackReason": "rejected (invalid_grant)"}
        return original_shell_call(command, payload, **kwargs)

    monkeypatch.setattr(calendar, "shell_call", revoked_shell_call)
    observed_threads.clear()
    with pytest.raises(OutlookReauthorizationRequired):
        await calendar.acquire_access_token()
    assert observed_threads and loop_thread_id not in observed_threads

    # 6. disconnect
    monkeypatch.setattr(calendar, "shell_call", original_shell_call)
    observed_threads.clear()
    await calendar.disconnect()
    assert observed_threads and loop_thread_id not in observed_threads


@pytest.mark.asyncio
async def test_sync_commit_cancellation_barrier_waits_before_releasing_mutation_lock(service, monkeypatch):
    from datetime import datetime, timedelta

    calendar, _calls = service
    loop = asyncio.get_running_loop()
    commit_entered = asyncio.Event()
    release_commit = threading.Event()
    commit_finished = threading.Event()
    real_commit = calendar._commit_sync_changes
    now = datetime.now(UTC)

    async def fake_graph_json(_session, url, _token, *, delta_request=False):
        if "/me?" in url:
            return {"displayName": "Alex", "mail": "alex@example.com"}
        if delta_request:
            return {
                "value": [
                    {
                        "id": "evt-barrier",
                        "subject": "Barrier Sync",
                        "start": {"dateTime": (now + timedelta(minutes=10)).isoformat(), "timeZone": "UTC"},
                        "end": {"dateTime": (now + timedelta(minutes=40)).isoformat(), "timeZone": "UTC"},
                    }
                ],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendarView/delta?$deltatoken=barrier",
            }
        if "/me/calendars?" in url:
            return {"value": [{"id": "primary-cal", "name": "Calendar", "isDefaultCalendar": True}]}
        return {"value": []}

    def blocked_commit(**kwargs):
        loop.call_soon_threadsafe(commit_entered.set)
        assert release_commit.wait(5), "Test must release blocked sync commit"
        try:
            return real_commit(**kwargs)
        finally:
            commit_finished.set()

    monkeypatch.setattr(calendar, "_graph_json", fake_graph_json)
    monkeypatch.setattr(calendar, "_commit_sync_changes", blocked_commit)

    sync_task = asyncio.create_task(calendar.sync(object()))
    try:
        await asyncio.wait_for(commit_entered.wait(), timeout=5.0)
        sync_task.cancel()
        await asyncio.sleep(0)
        assert not sync_task.done()
        assert calendar._mutation_lock.locked()
        assert not commit_finished.is_set()

        release_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sync_task, timeout=5.0)

        assert commit_finished.is_set()
        assert not calendar._mutation_lock.locked()
        row = (
            database._get_connection()
            .execute("SELECT id FROM outlook_calendar_events WHERE id='evt-barrier'")
            .fetchone()
        )
        assert row is not None
    finally:
        release_commit.set()
        await asyncio.gather(sync_task, return_exceptions=True)
