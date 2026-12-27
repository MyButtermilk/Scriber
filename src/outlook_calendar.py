"""Outlook public-desktop OAuth/PKCE and incremental calendar context."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, date as date_type, datetime, time as time_type, timedelta
from typing import Any, Literal, NamedTuple
from urllib.parse import SplitResult, quote, unquote, urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import ClientSession

from src import database as db
from src.runtime.cancellation import to_thread_cancellation_barrier

AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
GRAPH_DELTA = "https://graph.microsoft.com/v1.0/me/calendarView/delta"
GRAPH_CALENDARS = "https://graph.microsoft.com/v1.0/me/calendars"
GRAPH_ME = "https://graph.microsoft.com/v1.0/me"
SCOPES = "User.Read Calendars.Read Calendars.Read.Shared offline_access"
GRAPH_SYNC_TIMEOUT_SECONDS = 60.0
REAUTHORIZATION_REQUIRED_ERROR = "OutlookReauthorizationRequired"
_PERSONAL_CALENDAR_ID = "scriber:outlook:personal"
# Graph may use its OData spelling for delta and entity keys. Match the
# operation case-insensitively, but compare decoded opaque IDs exactly.
_GRAPH_PAGE_PATH = re.compile(
    r"/v1\.0/(?:me|users/(?P<user>[^/]+)|users\('(?P<user_key>[^/']+)'\))/"
    r"(?:(?P<delta>calendarView/(?:microsoft\.graph\.)?delta(?:\(\))?)"
    r"|(?P<catalog>calendars)"
    r"|(?P<view>calendars(?:/(?P<calendar>[^/]+)|\('(?P<calendar_key>[^/']+)'\))/calendarView))/?",
    re.IGNORECASE | re.ASCII,
)
_ABSENCE_NOTICE_SUBJECT_PATTERN = re.compile(r"\b(?:urlaub|krank)\b", re.IGNORECASE)
WINDOWS_TIMEZONE_TO_IANA = {
    "W. Europe Standard Time": "Europe/Berlin",
    "GMT Standard Time": "Europe/London",
    "Eastern Standard Time": "America/New_York",
    "Pacific Standard Time": "America/Los_Angeles",
}


class _GraphUnauthorized(RuntimeError):
    pass


class _GraphDeltaExpired(RuntimeError):
    pass


class _GraphResourceUnavailable(ValueError):
    """Graph denied access to the requested resource or could no longer find it."""


class OutlookReauthorizationRequired(ValueError):
    """The cached Outlook credential exists but can no longer authorize Graph."""

    def __init__(self) -> None:
        super().__init__("Outlook access expired or was revoked. Reconnect Outlook in Settings.")


def _normalize_public_client_id(value: Any) -> str:
    candidate = str(value or "").strip()
    if len(candidate) != 36:
        return ""
    try:
        parsed = UUID(candidate)
    except ValueError, AttributeError:
        return ""
    if parsed.int == 0 or str(parsed).casefold() != candidate.casefold():
        return ""
    return str(parsed)


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value, padded=False).decode("ascii")


def create_pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _graph_datetime_utc(value: Any) -> str:
    """Return a canonical offset-aware UTC timestamp from Graph DateTimeTimeZone."""
    if not isinstance(value, dict):
        return ""
    raw = value.get("dateTime")
    zone = value.get("timeZone")
    if not isinstance(raw, str) or not isinstance(zone, str | None):
        return ""
    raw = raw.strip()
    zone = (zone or "UTC").strip()
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            if zone.upper() in {"UTC", "ETC/UTC", "GMT"}:
                parsed = parsed.replace(tzinfo=UTC)
            else:
                parsed = parsed.replace(tzinfo=ZoneInfo(WINDOWS_TIMEZONE_TO_IANA.get(zone, zone)))
        return parsed.astimezone(UTC).isoformat()
    except ValueError, OverflowError, ZoneInfoNotFoundError:
        return ""


def _delta_window_needs_reseed(window_end: str, now: datetime) -> bool:
    if not window_end:
        return True
    try:
        parsed = datetime.fromisoformat(window_end.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    except ValueError:
        return True
    return parsed.astimezone(UTC) <= now + timedelta(days=7)


def _is_absence_notice_subject(subject: Any) -> bool:
    return bool(_ABSENCE_NOTICE_SUBJECT_PATTERN.search(str(subject or "")))


def _object_or_empty(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _valid_graph_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 2048
        and value == value.strip()
        and value not in (".", "..")
        and not re.search(r"[\x00-\x1f\x7f]", value)
    )


def _valid_graph_contact(contact: Any) -> bool:
    if not isinstance(contact, dict):
        return False
    email = contact.get("emailAddress", contact)
    if not isinstance(email, dict) or not isinstance(email.get("address"), str | None):
        return False
    status = contact.get("status")
    return isinstance(contact.get("type"), str | None) and (
        status is None or (isinstance(status, dict) and isinstance(status.get("response"), str | None))
    )


def _validate_graph_event(event: Any) -> tuple[str, bool]:
    """Return the event ID and whether this entry retires an earlier version."""
    invalid = "Microsoft Graph returned an invalid calendar event."
    if not isinstance(event, dict) or not _valid_graph_id(event.get("id")):
        raise ValueError(invalid)
    if "@removed" in event and not isinstance(event["@removed"], dict):
        raise ValueError(invalid)
    if not isinstance(event.get("isCancelled", False), bool):
        raise ValueError(invalid)
    if "@removed" in event or event.get("isCancelled"):
        # A tombstone need not carry times, attendees or any other event data.
        return event["id"], True
    attendees = event.get("attendees", [])
    if not isinstance(attendees, list) or not isinstance(event.get("isAllDay", False), bool):
        raise ValueError(invalid)
    organizer = event.get("organizer")
    if organizer is not None and not _valid_graph_contact(organizer):
        raise ValueError(invalid)
    if not all(_valid_graph_contact(attendee) for attendee in attendees):
        raise ValueError(invalid)
    return event["id"], False


class _CalendarSelection(NamedTuple):
    calendars: list[dict[str, Any]]
    selected_id: str
    storage_id: str


def _calendar_choices(
    calendars: list[dict[str, Any]], selected_id: str, account: dict[str, Any] | None
) -> _CalendarSelection:
    """Keep the personal delta selectable, including in caches predating this fallback."""
    default = next((item for item in calendars if item.get("isDefault") is True), None)
    if default is None and account and account.get("address"):
        # The picker needs a nonempty ID. isDefault maps it back to the ""
        # storage key, and this local ID is never sent to Microsoft.
        name = str(account.get("name") or "")[:200]
        address = str(account["address"])[:320]
        default = {
            "id": _PERSONAL_CALENDAR_ID,
            "name": name or address[:200],
            "isDefault": True,
            "ownerName": name,
            "ownerAddress": address,
        }
        calendars = [default, *calendars]
    selected = next((item for item in calendars if item["id"] == selected_id), default)
    if selected is None:
        return _CalendarSelection(calendars, "", "")
    storage_id = "" if selected.get("isDefault") is True else selected["id"]
    return _CalendarSelection(calendars, selected["id"], storage_id)


class OutlookCalendarService:
    def __init__(self, shell_call: Callable[..., dict[str, Any]], client_id: str) -> None:
        self.shell_call = shell_call
        self.client_id = _normalize_public_client_id(client_id)
        self._pending: dict[str, tuple[str, str, float]] = {}
        self._claimed_pending: set[str] = set()
        # OAuth callbacks, cancellation, disconnect, and status reads can cross
        # the aiohttp loop / worker-thread boundary. Keep the short-lived PKCE
        # verifier map linearizable so a stale callback cannot observe or revive
        # a state that disconnect/cancel already invalidated.
        self._pending_lock = threading.RLock()
        self._access_token = ""
        self._access_token_expires_at = 0.0
        # A refresh and disconnect must not race over the persisted delta cursor
        # or Windows Credential Manager token. Read-only cached event queries do
        # not take this lock.
        self._mutation_lock = asyncio.Lock()
        self._initialize()

    def _initialize(self) -> None:
        with db._get_connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS outlook_calendar_state (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    delta_link TEXT NOT NULL DEFAULT '',
                    window_start TEXT NOT NULL DEFAULT '',
                    window_end TEXT NOT NULL DEFAULT '',
                    last_sync_at TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    account_json TEXT NOT NULL DEFAULT '{}',
                    calendars_json TEXT NOT NULL DEFAULT '[]',
                    selected_calendar_id TEXT NOT NULL DEFAULT ''
                );
                INSERT OR IGNORE INTO outlook_calendar_state(id) VALUES (1);
                CREATE TABLE IF NOT EXISTS outlook_calendar_events (
                    id TEXT PRIMARY KEY,
                    calendar_id TEXT NOT NULL DEFAULT '',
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
                );
                CREATE INDEX IF NOT EXISTS idx_outlook_events_start ON outlook_calendar_events(start_at);
            """)
            state_columns = {row["name"] for row in conn.execute("PRAGMA table_info(outlook_calendar_state)")}
            if "account_json" not in state_columns:
                conn.execute("ALTER TABLE outlook_calendar_state ADD COLUMN account_json TEXT NOT NULL DEFAULT '{}'")
            if "calendars_json" not in state_columns:
                conn.execute("ALTER TABLE outlook_calendar_state ADD COLUMN calendars_json TEXT NOT NULL DEFAULT '[]'")
            if "selected_calendar_id" not in state_columns:
                conn.execute(
                    "ALTER TABLE outlook_calendar_state ADD COLUMN selected_calendar_id TEXT NOT NULL DEFAULT ''"
                )
            if "delta_window_version" not in state_columns:
                # Earlier versions moved the stored window without a new cursor.
                # Clear it once, so that the next sync requests a current window.
                conn.execute(
                    "ALTER TABLE outlook_calendar_state ADD COLUMN delta_window_version INTEGER NOT NULL DEFAULT 1"
                )
                conn.execute("UPDATE outlook_calendar_state SET window_start='',window_end=''")
            event_columns = {row["name"] for row in conn.execute("PRAGMA table_info(outlook_calendar_events)")}
            for name, declaration in (
                ("calendar_id", "TEXT NOT NULL DEFAULT ''"),
                ("location", "TEXT NOT NULL DEFAULT ''"),
                ("is_all_day", "INTEGER NOT NULL DEFAULT 0"),
                ("etag", "TEXT NOT NULL DEFAULT ''"),
                ("synced_at", "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in event_columns:
                    conn.execute(f"ALTER TABLE outlook_calendar_events ADD COLUMN {name} {declaration}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outlook_events_calendar ON outlook_calendar_events(calendar_id)"
            )
            conn.commit()

    @property
    def configured(self) -> bool:
        return bool(self.client_id)

    @property
    def authorization_pending(self) -> bool:
        with self._pending_lock:
            self._prune_pending_locked()
            return bool(self._pending)

    def _prune_pending_locked(self, now: float | None = None) -> None:
        """Drop expired PKCE states while ``_pending_lock`` is held."""
        deadline = time.monotonic() if now is None else now
        expired = [
            key for key, pending in self._pending.items() if pending[2] < deadline and key not in self._claimed_pending
        ]
        for key in expired:
            self._pending.pop(key, None)

    def _pending_state(self, state: str) -> tuple[str, str, float] | None:
        with self._pending_lock:
            self._prune_pending_locked()
            return self._pending.get(state)

    def _remove_pending_state(self, state: str, *, force: bool = False) -> bool:
        with self._pending_lock:
            if state in self._claimed_pending and not force:
                return False
            removed = self._pending.pop(state, None) is not None
            self._claimed_pending.discard(state)
            return removed

    def _claim_pending_state(self, state: str, expected: tuple[str, str, float]) -> bool:
        """Atomically claim a still-current PKCE state after code exchange.

        Claimed states remain visible as pending until the account-cache reset
        commits, but cancellation can no longer invalidate them. This preserves
        the read guard while giving connect/cancel one linearization point.
        """
        with self._pending_lock:
            self._prune_pending_locked()
            if self._pending.get(state) != expected:
                return False
            self._claimed_pending.add(state)
            return True

    @staticmethod
    @contextmanager
    def _read_snapshot():
        """Read related calendar rows from one SQLite WAL snapshot.

        The database helper reuses a thread-local connection. A caller can
        already own a transaction, so only begin/roll back a read transaction
        when this method owns it. The explicit ``BEGIN`` is important: without
        it, two SELECT statements may observe opposite sides of an account
        switch, sync, or disconnect transaction.
        """
        conn = db._get_connection()
        owns_transaction = not conn.in_transaction
        if owns_transaction:
            conn.execute("BEGIN")
        try:
            yield conn
        finally:
            if owns_transaction and conn.in_transaction:
                conn.rollback()

    def redirect_uri(self) -> str:
        port = max(1, min(65535, int(os.getenv("SCRIBER_WEB_PORT", "8765") or 8765)))
        return f"http://localhost:{port}/api/calendar/outlook/callback"

    def begin_connect(self, *, open_browser: bool = True) -> dict[str, Any]:
        if not self.configured:
            raise ValueError("SCRIBER_OUTLOOK_CLIENT_ID is not configured for this build.")
        now = time.monotonic()
        with self._pending_lock:
            self._prune_pending_locked(now)
            reusable = next(
                (
                    (pending_state, pending)
                    for pending_state, pending in self._pending.items()
                    if pending_state not in self._claimed_pending
                ),
                None,
            )
            if reusable is not None:
                state, (verifier, redirect_uri, expires_at) = reusable
                reused = True
            elif self._claimed_pending:
                raise ValueError("Outlook sign-in is being completed. Return to Scriber in a moment.")
            else:
                verifier, _challenge = create_pkce_pair()
                state = secrets.token_urlsafe(32)
                redirect_uri = self.redirect_uri()
                expires_at = now + 600.0
                self._pending[state] = (verifier, redirect_uri, expires_at)
                reused = False
        # Reconstructing the S256 challenge makes a repeated Connect click
        # reopen the one active browser flow instead of creating another OAuth
        # state that could keep Settings stuck in "authorization pending" after
        # the user completed the first tab.
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        url = (
            AUTHORITY
            + "?"
            + urlencode(
                {
                    "client_id": self.client_id,
                    "response_type": "code",
                    "redirect_uri": redirect_uri,
                    "response_mode": "query",
                    "scope": SCOPES,
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
            )
        )
        if open_browser:
            webbrowser.open(url, new=2)
        return {
            "authorizationUrl": url,
            "expiresIn": max(1, int(expires_at - now)),
            "redirectUri": redirect_uri,
            "reused": reused,
        }

    async def complete_connect(self, state: str, code: str) -> None:
        pending = self._pending_state(state)
        if pending is None or not code:
            raise ValueError("Outlook authorization state is invalid or expired.")
        try:
            async with self._mutation_lock:
                # Disconnect or cancel may have run while this callback waited
                # for the mutation lane. Re-read the exact tuple under the
                # thread lock; never continue with a stale captured verifier.
                current = self._pending_state(state)
                if current is None or current != pending:
                    raise ValueError("Outlook authorization state is invalid or expired.")
                verifier, redirect_uri, _ = current
                response = await asyncio.to_thread(
                    self.shell_call,
                    "outlookAuthorizationCodeExchange",
                    {"clientId": self.client_id, "code": code, "codeVerifier": verifier, "redirectUri": redirect_uri},
                    timeout_seconds=25.0,
                )
                if not response.get("success"):
                    raise ValueError(str(response.get("fallbackReason") or "Outlook authorization failed."))
                # The shell exchange can take up to 25 seconds. Cancellation is
                # allowed to invalidate the PKCE state during that await. Claim
                # it atomically only after the shell returns; if cancellation
                # won, remove the newly stored credential rather than reviving
                # a connection from a stale worker result.
                if not self._claim_pending_state(state, current):
                    self._access_token = ""
                    self._access_token_expires_at = 0.0
                    cleanup = await asyncio.to_thread(
                        self.shell_call,
                        "outlookCredentialDelete",
                        {},
                        timeout_seconds=3.0,
                    )
                    if not cleanup.get("success"):
                        raise ValueError("Outlook authorization was canceled and credential cleanup failed.")
                    raise ValueError("Outlook authorization state is invalid or expired.")
                self._remember_access_token(response.get("payload", {}))
                # Treat every successful authorization as a potential account
                # switch. The pending flag stays set until this transaction
                # commits, so event reads cannot expose old attendees under the
                # newly stored Windows credential.
                try:
                    await to_thread_cancellation_barrier(self._reset_local_calendar_state)
                except Exception:
                    self._access_token = ""
                    self._access_token_expires_at = 0.0
                    await asyncio.to_thread(
                        self.shell_call,
                        "outlookCredentialDelete",
                        {},
                        timeout_seconds=3.0,
                    )
                    raise
        finally:
            self._remove_pending_state(state, force=True)

    @staticmethod
    def _reset_local_calendar_state() -> None:
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM outlook_calendar_events")
            conn.execute(
                """UPDATE outlook_calendar_state SET delta_link='',window_start='',
                   window_end='',last_sync_at='',last_error='',account_json='{}',
                   calendars_json='[]',selected_calendar_id=''
                   WHERE id=1"""
            )
            conn.commit()

    def cancel_connect(self, state: str) -> None:
        if state and self._remove_pending_state(state):
            with db._get_connection() as conn:
                # Canceling a reconnect does not make Microsoft's rejected
                # refresh token valid again. The conditional write is atomic so
                # a concurrent sync cannot set reauthorization-required between
                # a separate read and this cancellation update.
                conn.execute(
                    """UPDATE outlook_calendar_state SET last_error='AuthorizationCanceled'
                       WHERE id=1 AND COALESCE(last_error,'')<>?""",
                    (REAUTHORIZATION_REQUIRED_ERROR,),
                )
                conn.commit()

    def _remember_access_token(self, payload: Any) -> str:
        if not isinstance(payload, dict) or not str(payload.get("accessToken", "")):
            raise ValueError("Outlook access token was not returned by the private shell.")
        self._access_token = str(payload["accessToken"])
        self._access_token_expires_at = time.monotonic() + max(30, int(payload.get("expiresIn", 0)) - 60)
        return self._access_token

    @staticmethod
    def _token_failure_requires_reauthorization(response: Any) -> bool:
        if not isinstance(response, dict):
            return False
        reason = str(response.get("fallbackReason") or "").casefold()
        # Microsoft documents invalid_grant as the refresh-token rejection for
        # revoked/expired credentials. interaction_required is also terminal
        # for the non-interactive desktop refresh flow. A corrupt credential
        # can only be repaired by replacing it through the PKCE flow.
        return any(
            marker in reason
            for marker in (
                "(invalid_grant)",
                "(interaction_required)",
                "stored outlook credential is invalid",
            )
        )

    async def _reauthorization_required(self) -> OutlookReauthorizationRequired:
        self._access_token = ""
        self._access_token_expires_at = 0.0
        await to_thread_cancellation_barrier(self.record_sync_error, REAUTHORIZATION_REQUIRED_ERROR)
        return OutlookReauthorizationRequired()

    async def acquire_access_token(self) -> str:
        if self._access_token and time.monotonic() < self._access_token_expires_at:
            return self._access_token
        response = await asyncio.to_thread(
            self.shell_call,
            "outlookTokenAcquire",
            {"clientId": self.client_id},
            timeout_seconds=25.0,
        )
        if not response.get("success"):
            if self._token_failure_requires_reauthorization(response):
                raise await self._reauthorization_required()
            raise ValueError(str(response.get("fallbackReason") or "Outlook token refresh failed."))
        return self._remember_access_token(response.get("payload", {}))

    @staticmethod
    def _validate_graph_url(url: str) -> SplitResult:
        invalid = "Microsoft Graph pagination returned an invalid endpoint."
        if not isinstance(url, str) or len(url) > 16_384 or re.search(r"[\x00-\x20\x7f\\#]", url):
            raise ValueError(invalid)
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise ValueError(invalid) from None
        if parsed.scheme != "https" or parsed.netloc.lower() not in ("graph.microsoft.com", "graph.microsoft.com:443"):
            raise ValueError(invalid)
        return parsed

    @classmethod
    def _calendar_link(
        cls,
        url: str,
        resource: Literal["catalog", "delta", "view"],
        *,
        user_keys: set[str],
        calendar_id: str = "",
    ) -> str:
        """Only a continuation of this exact request can affect its snapshot."""
        parsed = cls._validate_graph_url(url)
        match = _GRAPH_PAGE_PATH.fullmatch(parsed.path)
        invalid = "Microsoft Graph pagination returned an invalid calendar endpoint."
        if not parsed.query or not match or not match[resource]:
            raise ValueError(invalid)
        user = unquote(match["user"] or match["user_key"] or "")
        if "@" in user:
            user = user.lower()
        calendar = match["calendar"] or match["calendar_key"]
        if (user and user not in user_keys) or (calendar and unquote(calendar) != calendar_id):
            raise ValueError(invalid)
        # Leave Graph's opaque continuation parameters and escaping untouched.
        return url

    async def _graph_json(
        self,
        session: ClientSession,
        url: str,
        token: str,
        *,
        delta_request: bool = False,
    ) -> dict[str, Any]:
        self._validate_graph_url(url)
        async with session.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Prefer": 'outlook.timezone="UTC"',
            },
            allow_redirects=False,
        ) as response:
            if response.status == 401:
                raise _GraphUnauthorized()
            if delta_request and response.status == 410:
                # Graph explicitly expires delta tokens. The caller retries once
                # from a fresh bounded calendarView snapshot.
                raise _GraphDeltaExpired()
            if response.status != 200:
                error = _GraphResourceUnavailable if response.status in (403, 404) else ValueError
                raise error(f"Microsoft Graph request failed (HTTP {response.status}).")
            payload = await response.json()
        if not isinstance(payload, dict):
            raise ValueError("Microsoft Graph returned an invalid JSON object.")
        return payload

    @staticmethod
    def _account_payload(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        aliases = []
        for candidate in (value.get("mail"), value.get("userPrincipalName")):
            if not isinstance(candidate, str):
                continue
            address = candidate.strip().lower()
            if (
                address
                and len(address) <= 320
                and re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", address)
                and address not in aliases
            ):
                aliases.append(address)
        if not aliases:
            return None
        return {
            "name": str(value.get("displayName") or "").strip()[:200],
            "address": aliases[0],
            "aliases": aliases,
        }

    @staticmethod
    def _calendar_event_storage_id(calendar_id: str, event_id: str) -> str:
        if not calendar_id:
            return event_id
        return hashlib.sha256(f"{calendar_id}\0{event_id}".encode()).hexdigest()

    @staticmethod
    def _calendar_payload(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        calendar_id = value.get("id")
        if not _valid_graph_id(calendar_id) or calendar_id == _PERSONAL_CALENDAR_ID:
            return None
        if not isinstance(value.get("isDefaultCalendar"), bool):
            return None
        owner = _object_or_empty(value.get("owner"))
        owner_address = str(owner.get("address") or "").strip().lower()
        if owner_address and (len(owner_address) > 320 or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", owner_address)):
            owner_address = ""
        return {
            "id": calendar_id,
            "name": str(value.get("name") or "").strip()[:200],
            "isDefault": bool(value["isDefaultCalendar"]),
            "ownerName": str(owner.get("name") or "").strip()[:200],
            "ownerAddress": owner_address,
        }

    @classmethod
    def _cached_calendar_choices(cls, state: Any) -> _CalendarSelection:
        if state is None:
            return _CalendarSelection([], "", "")
        calendars = [
            item
            for item in cls._load_json(state["calendars_json"], [])
            if isinstance(item, dict) and _valid_graph_id(item.get("id"))
        ]
        account = cls._load_json(state["account_json"], {}) if state["last_sync_at"] else None
        return _calendar_choices(calendars, str(state["selected_calendar_id"] or ""), account)

    async def _additional_calendar_events(
        self,
        session: ClientSession,
        token: str,
        start: datetime,
        end: datetime,
        *,
        user_keys: set[str],
    ) -> tuple[list[tuple[str, str, dict[str, Any]]], dict[str, set[str]], list[dict[str, Any]]]:
        calendars: list[str] = []
        calendar_catalog: dict[str, dict[str, Any]] = {}
        url = GRAPH_CALENDARS + "?" + urlencode({"$select": "id,name,isDefaultCalendar,owner"})
        visited_urls: set[str] = set()
        while url:
            if url in visited_urls or len(visited_urls) >= 100:
                raise ValueError("Microsoft Graph calendar pagination did not terminate.")
            visited_urls.add(url)
            payload = await self._graph_json(session, url, token)
            values = payload.get("value")
            if not isinstance(values, list):
                raise ValueError("Microsoft Graph calendar list is invalid.")
            for item in values:
                calendar = self._calendar_payload(item)
                if calendar is None:
                    raise ValueError("Microsoft Graph returned an invalid calendar.")
                calendar_id = calendar["id"]
                if calendar_id in calendar_catalog:
                    if calendar_catalog[calendar_id]["isDefault"] != calendar["isDefault"]:
                        raise ValueError("Microsoft Graph returned inconsistent calendar metadata.")
                    continue
                calendar_catalog[calendar_id] = calendar
                if not calendar["isDefault"]:
                    calendars.append(calendar_id)
                    if len(calendars) > 100:
                        raise ValueError("Microsoft Graph returned too many calendars.")
            url = (
                self._calendar_link(payload["@odata.nextLink"], "catalog", user_keys=user_keys)
                if "@odata.nextLink" in payload
                else ""
            )

        changes: list[tuple[str, str, dict[str, Any]]] = []
        snapshots: dict[str, set[str]] = {}
        event_count = 0
        for calendar_id in calendars:
            staged: dict[str, dict[str, Any]] = {}
            url = f"{GRAPH_CALENDARS}/{quote(calendar_id, safe='')}/calendarView?" + urlencode(
                {
                    "startDateTime": start.isoformat(),
                    "endDateTime": end.isoformat(),
                }
            )
            visited_urls = set()
            while url:
                if url in visited_urls or len(visited_urls) >= 100:
                    raise ValueError("Microsoft Graph calendar-view pagination did not terminate.")
                visited_urls.add(url)
                try:
                    payload = await self._graph_json(session, url, token)
                except _GraphResourceUnavailable:
                    # A share may be revoked between listing it and reading any
                    # page. Discard its staged pages and let reconciliation retire
                    # the old cache just as it would for a delisted calendar.
                    break
                values = payload.get("value")
                if not isinstance(values, list):
                    raise ValueError("Microsoft Graph calendar-view payload is invalid.")
                for event in values:
                    event_count += 1
                    if event_count > 10_000:
                        raise ValueError("Microsoft Graph returned too many calendar events.")
                    graph_id, retired = _validate_graph_event(event)
                    event_id = self._calendar_event_storage_id(calendar_id, graph_id)
                    if retired:
                        staged.pop(event_id, None)
                    else:
                        staged[event_id] = event
                url = (
                    self._calendar_link(
                        payload["@odata.nextLink"], "view", user_keys=user_keys, calendar_id=calendar_id
                    )
                    if "@odata.nextLink" in payload
                    else ""
                )
            else:
                snapshots[calendar_id] = set(staged)
                changes.extend((event_id, calendar_id, event) for event_id, event in staged.items())
        accessible = [
            calendar for calendar in calendar_catalog.values() if calendar["isDefault"] or calendar["id"] in snapshots
        ]
        return changes, snapshots, accessible

    @staticmethod
    def _read_sync_state() -> tuple[str, str, str]:
        row = (
            db._get_connection()
            .execute("SELECT window_end, delta_link, selected_calendar_id FROM outlook_calendar_state WHERE id=1")
            .fetchone()
        )
        if row is None:
            return "", "", ""
        return (
            str(row["window_end"] or ""),
            str(row["delta_link"] or ""),
            str(row["selected_calendar_id"] or ""),
        )

    @staticmethod
    def _commit_sync_changes(
        *,
        changes: list[tuple[str, str, dict[str, Any]]],
        reseeding: bool,
        snapshot_ids: set[str],
        additional_snapshots: dict[str, set[str]],
        delta_link: str,
        start: datetime,
        end: datetime,
        now: datetime,
        account: dict[str, Any],
        calendar_catalog: list[dict[str, Any]],
        selected_calendar_id: str,
    ) -> int:
        changed = 0
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for event_id, calendar_id, event in changes:
                if "@removed" in event or event.get("isCancelled"):
                    conn.execute("DELETE FROM outlook_calendar_events WHERE id=?", (event_id,))
                    changed += 1
                    continue
                start_at = _graph_datetime_utc(event.get("start"))
                end_at = _graph_datetime_utc(event.get("end"))
                if not start_at or not end_at or end_at < start_at:
                    # Skipping the row would advance the cursor while keeping
                    # stale participants, or silently erase an event on reseed.
                    raise ValueError("Microsoft Graph returned an invalid calendar event time.")
                online = _object_or_empty(event.get("onlineMeeting"))
                location = _object_or_empty(event.get("location"))
                conn.execute(
                    """INSERT INTO outlook_calendar_events
                       (id,calendar_id,subject,start_at,end_at,organizer_json,attendees_json,
                        join_url,location,is_all_day,is_cancelled,etag,synced_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                       calendar_id=excluded.calendar_id,subject=excluded.subject,
                       start_at=excluded.start_at,end_at=excluded.end_at,
                       organizer_json=excluded.organizer_json,attendees_json=excluded.attendees_json,
                       join_url=excluded.join_url,location=excluded.location,
                       is_all_day=excluded.is_all_day,is_cancelled=excluded.is_cancelled,
                       etag=excluded.etag,synced_at=excluded.synced_at,
                       updated_at=excluded.updated_at""",
                    (
                        event_id,
                        calendar_id,
                        str(event.get("subject", ""))[:500],
                        start_at,
                        end_at,
                        json.dumps(event.get("organizer") or {}, ensure_ascii=False),
                        json.dumps(event.get("attendees") or [], ensure_ascii=False),
                        str(online.get("joinUrl") or event.get("onlineMeetingUrl") or "")[:2048],
                        str(location.get("displayName") or "")[:500],
                        int(bool(event.get("isAllDay"))),
                        int(bool(event.get("isCancelled"))),
                        str(event.get("@odata.etag") or "")[:500],
                        now.isoformat(),
                        str(event.get("lastModifiedDateTime") or now.isoformat()),
                    ),
                )
                changed += 1
            if reseeding:
                # A fresh delta response is a complete snapshot for this rolling
                # window. Reconcile only after all pages succeeded so a network
                # failure cannot destroy the last usable calendar cache.
                cached_ids = {
                    str(item["id"])
                    for item in conn.execute("SELECT id FROM outlook_calendar_events WHERE calendar_id=''").fetchall()
                }
                for stale_id in cached_ids - snapshot_ids:
                    conn.execute("DELETE FROM outlook_calendar_events WHERE id=?", (stale_id,))
            current_additional_calendars = set(additional_snapshots)
            cached_additional_calendars = {
                str(item["calendar_id"])
                for item in conn.execute(
                    "SELECT DISTINCT calendar_id FROM outlook_calendar_events WHERE calendar_id<>''"
                ).fetchall()
            }
            for stale_calendar_id in cached_additional_calendars - current_additional_calendars:
                conn.execute(
                    "DELETE FROM outlook_calendar_events WHERE calendar_id=?",
                    (stale_calendar_id,),
                )
            for calendar_id, current_ids in additional_snapshots.items():
                cached_ids = {
                    str(item["id"])
                    for item in conn.execute(
                        "SELECT id FROM outlook_calendar_events WHERE calendar_id=?",
                        (calendar_id,),
                    ).fetchall()
                }
                for stale_id in cached_ids - current_ids:
                    conn.execute("DELETE FROM outlook_calendar_events WHERE id=?", (stale_id,))
            conn.execute(
                """UPDATE outlook_calendar_state SET delta_link=?,
                   window_start=COALESCE(?,window_start),window_end=COALESCE(?,window_end),
                   last_sync_at=?,last_error='',account_json=?,calendars_json=?,
                   selected_calendar_id=? WHERE id=1""",
                (
                    delta_link,
                    # A delta cursor stays bound to the window it was created with.
                    # Moving only the stored end would prevent every new window.
                    start.isoformat() if reseeding else None,
                    end.isoformat() if reseeding else None,
                    now.isoformat(),
                    json.dumps(account, ensure_ascii=False),
                    json.dumps(calendar_catalog, ensure_ascii=False),
                    selected_calendar_id,
                ),
            )
            conn.commit()
        return changed

    async def _sync_with_token(
        self,
        session: ClientSession,
        token: str,
        *,
        force_reseed: bool = False,
    ) -> int:
        window_end, saved_delta_link, saved_selected_calendar_id = await asyncio.to_thread(self._read_sync_state)
        now = datetime.now(UTC)
        start, end = now - timedelta(days=1), now + timedelta(days=30)
        reseeding = force_reseed or not saved_delta_link or _delta_window_needs_reseed(window_end, now)
        url = "" if reseeding else saved_delta_link
        if not url:
            url = (
                GRAPH_DELTA
                + "?"
                + urlencode(
                    {
                        "startDateTime": start.isoformat(),
                        "endDateTime": end.isoformat(),
                    }
                )
            )

        account_response = await self._graph_json(
            session,
            GRAPH_ME + "?" + urlencode({"$select": "id,displayName,mail,userPrincipalName"}),
            token,
        )
        account = self._account_payload(account_response)
        if account is None:
            raise ValueError("Microsoft Graph did not return a usable Outlook account identity.")
        # A continuation can spell /me as /users/{id} or /users/{UPN}.
        # The mailbox's mail alias alone is not a Graph user key.
        user_keys: set[str] = set()
        if _valid_graph_id(account_response.get("id")):
            user_keys.add(account_response["id"])
        upn = account_response.get("userPrincipalName")
        if isinstance(upn, str) and upn.strip().lower() in account["aliases"]:
            user_keys.add(upn.strip().lower())
        if not reseeding:
            self._calendar_link(url, "delta", user_keys=user_keys)

        # Stage every page before mutating SQLite. A timeout on page N must not
        # leave a partly refreshed attendee list or advance the delta cursor.
        delta_link = ""
        snapshot_ids: set[str] = set()
        changes: list[tuple[str, str, dict[str, Any]]] = []
        visited_urls: set[str] = set()
        while url:
            if url in visited_urls or len(visited_urls) >= 100:
                raise ValueError("Microsoft Graph calendar pagination did not terminate.")
            visited_urls.add(url)
            payload = await self._graph_json(session, url, token, delta_request=True)
            values = payload.get("value")
            if not isinstance(values, list):
                raise ValueError("Microsoft Graph calendar payload is invalid.")
            for event in values:
                event_id, retired = _validate_graph_event(event)
                changes.append((event_id, "", event))
                if retired:
                    snapshot_ids.discard(event_id)
                else:
                    snapshot_ids.add(event_id)
            if "@odata.nextLink" in payload:
                url = self._calendar_link(payload["@odata.nextLink"], "delta", user_keys=user_keys)
            else:
                # Only the last page can acknowledge all preceding changes.
                delta_link = payload.get("@odata.deltaLink", "")
                break

        if not delta_link:
            raise ValueError("Microsoft Graph calendar sync did not return a delta cursor.")
        self._calendar_link(delta_link, "delta", user_keys=user_keys)

        additional_changes, additional_snapshots, calendar_catalog = await self._additional_calendar_events(
            session, token, start, end, user_keys=user_keys
        )
        changes.extend(additional_changes)

        choices = _calendar_choices(calendar_catalog, saved_selected_calendar_id, account)

        return int(
            await to_thread_cancellation_barrier(
                self._commit_sync_changes,
                changes=changes,
                reseeding=reseeding,
                snapshot_ids=snapshot_ids,
                additional_snapshots=additional_snapshots,
                delta_link=delta_link,
                start=start,
                end=end,
                now=now,
                account=account,
                calendar_catalog=choices.calendars,
                selected_calendar_id=choices.selected_id,
            )
        )

    @staticmethod
    def _check_sync_authorization() -> None:
        row = db._get_connection().execute("SELECT last_error FROM outlook_calendar_state WHERE id=1").fetchone()
        if row is not None and row["last_error"] == REAUTHORIZATION_REQUIRED_ERROR:
            raise OutlookReauthorizationRequired()

    async def sync(self, session: ClientSession) -> int:
        # Bound the entire operation as well as each aiohttp request. A long
        # pagination chain must not monopolize the mutation lane indefinitely
        # and block a user's explicit refresh or disconnect action.
        async with asyncio.timeout(GRAPH_SYNC_TIMEOUT_SECONDS):
            async with self._mutation_lock:
                # Another refresh may have exhausted its 401 retry while this
                # request was queued. Only a new authorization can clear that.
                await asyncio.to_thread(self._check_sync_authorization)
                force_reseed = False
                retried_unauthorized = False
                retried_expired_delta = False
                while True:
                    token = await self.acquire_access_token()
                    try:
                        return await self._sync_with_token(session, token, force_reseed=force_reseed)
                    except _GraphUnauthorized as exc:
                        if retried_unauthorized:
                            raise await self._reauthorization_required() from exc
                        retried_unauthorized = True
                        self._access_token = ""
                        self._access_token_expires_at = 0.0
                    except _GraphDeltaExpired as exc:
                        if retried_expired_delta:
                            raise ValueError("Microsoft Graph delta cursor could not be renewed.") from exc
                        retried_expired_delta = True
                        force_reseed = True

    async def disconnect(self) -> None:
        async with self._mutation_lock:
            response = await asyncio.to_thread(self.shell_call, "outlookCredentialDelete", {}, timeout_seconds=3.0)
            if not response.get("success"):
                raise ValueError(str(response.get("fallbackReason") or "Outlook credential deletion failed."))
            payload = _object_or_empty(response.get("payload"))
            if payload.get("credentialStored") is True or payload.get("deleted") is False:
                raise ValueError("Outlook credential deletion was not confirmed by the private shell.")
            self._access_token = ""
            self._access_token_expires_at = 0.0
            with self._pending_lock:
                self._pending.clear()
                self._claimed_pending.clear()
            await to_thread_cancellation_barrier(self._reset_local_calendar_state)

    @classmethod
    def _select_calendar_in_db(cls, normalized_id: str) -> None:
        with db._get_connection() as conn:
            state = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
            choices = cls._cached_calendar_choices(state)
            if not any(calendar["id"] == normalized_id for calendar in choices.calendars):
                raise ValueError("Choose an available Outlook calendar.")
            conn.execute(
                "UPDATE outlook_calendar_state SET selected_calendar_id=? WHERE id=1",
                (normalized_id,),
            )
            conn.commit()

    async def select_calendar(self, calendar_id: str) -> None:
        normalized_id = str(calendar_id or "").strip()
        if not normalized_id or len(normalized_id) > 2048:
            raise ValueError("Choose an available Outlook calendar.")
        async with self._mutation_lock:
            await to_thread_cancellation_barrier(self._select_calendar_in_db, normalized_id)

    def record_sync_error(self, error_type: str) -> None:
        """Persist only a bounded error class; Graph/token details stay out of SQLite."""
        safe = "".join(char for char in str(error_type) if char.isalnum() or char in "_-")[:80]
        with db._get_connection() as conn:
            # Route/background error reporting happens outside the mutation
            # lock. A late transient failure must not undo rejected credentials.
            conn.execute(
                "UPDATE outlook_calendar_state SET last_error=? WHERE id=1 AND last_error<>?",
                (safe or "CalendarSyncError", REAUTHORIZATION_REQUIRED_ERROR),
            )
            conn.commit()

    def _read_status_snapshot(self) -> dict[str, Any]:
        with self._pending_lock:
            self._prune_pending_locked()
            authorization_pending = bool(self._pending)
            with self._read_snapshot() as conn:
                state = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
                choices = self._cached_calendar_choices(state)
                account = self._load_json(state["account_json"], {})
                if not isinstance(account, dict) or not account.get("address"):
                    account = None
                if authorization_pending:
                    account = None
                    next_event = None
                else:
                    next_event = next(
                        (
                            candidate
                            for candidate in conn.execute(
                                """SELECT *
                                   FROM outlook_calendar_events
                                   WHERE calendar_id=? AND is_cancelled=0 AND end_at>=?
                                   ORDER BY start_at,id""",
                                (choices.storage_id, datetime.now(UTC).isoformat()),
                            )
                            if not _is_absence_notice_subject(candidate["subject"])
                        ),
                        None,
                    )
        reauthorization_required = str(state["last_error"] or "") == REAUTHORIZATION_REQUIRED_ERROR
        return {
            "authorization_pending": authorization_pending,
            "reauthorization_required": reauthorization_required,
            "last_sync_at": "" if authorization_pending else state["last_sync_at"],
            "last_error": state["last_error"],
            "account": account,
            "calendars": [] if authorization_pending else choices.calendars,
            "selected_calendar_id": "" if authorization_pending else choices.selected_id,
            "next_event": self._calendar_event_payload(next_event, account=account) if next_event else None,
        }

    async def status(self) -> dict[str, Any]:
        credential_status_available = True
        try:
            shell = await asyncio.to_thread(self.shell_call, "outlookCredentialStatus", {}, timeout_seconds=2.0)
        except Exception:
            shell = {}
            credential_status_available = False
        credential_stored = bool(
            shell.get("success") and isinstance(shell.get("payload"), dict) and shell["payload"].get("credentialStored")
        )
        snapshot = await asyncio.to_thread(self._read_status_snapshot)
        reauthorization_required = snapshot["reauthorization_required"]
        return {
            "configured": self.configured,
            # Credential Manager only proves that a refresh token exists. A
            # rejected token must not keep presenting a misleading Connected
            # state while the last good local calendar snapshot remains usable.
            "connected": credential_stored and not reauthorization_required,
            "credentialStatusAvailable": credential_status_available,
            "authorizationPending": snapshot["authorization_pending"],
            "reauthRequired": reauthorization_required,
            "scopes": SCOPES.split(),
            "lastSyncAt": snapshot["last_sync_at"],
            "lastError": snapshot["last_error"],
            "account": snapshot["account"],
            "calendars": snapshot["calendars"],
            "selectedCalendarId": snapshot["selected_calendar_id"],
            "nextEvent": snapshot["next_event"],
        }

    def current_event(self) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        now_value = now.isoformat()
        lower = (now - timedelta(minutes=15)).isoformat()
        upper = (now + timedelta(minutes=10)).isoformat()
        with self._pending_lock:
            self._prune_pending_locked()
            if self._pending:
                return None
            with self._read_snapshot() as conn:
                state = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
                storage_calendar_id = self._cached_calendar_choices(state).storage_id
                row = next(
                    (
                        candidate
                        for candidate in conn.execute(
                            """SELECT *
                               FROM outlook_calendar_events
                               WHERE calendar_id=? AND is_cancelled=0 AND start_at<=? AND end_at>=?
                               ORDER BY
                                 is_all_day ASC,
                                 CASE
                                   WHEN start_at<=? AND end_at>=? THEN 0
                                   WHEN start_at>? THEN 1
                                   ELSE 2
                                 END ASC,
                                 CASE WHEN start_at<=? AND end_at>=? THEN start_at END DESC,
                                 CASE WHEN start_at>? THEN start_at END ASC,
                                 CASE WHEN end_at<? THEN end_at END DESC,
                                 id ASC""",
                            (
                                storage_calendar_id,
                                upper,
                                lower,
                                now_value,
                                now_value,
                                now_value,
                                now_value,
                                now_value,
                                now_value,
                                now_value,
                            ),
                        )
                        if not _is_absence_notice_subject(candidate["subject"])
                    ),
                    None,
                )
        if row is None:
            return None
        account = self._load_json(state["account_json"], {}) if state else {}
        return self._calendar_event_payload(row, account=account)

    def event_snapshot(self, event_id: str) -> dict[str, Any] | None:
        """Return a fully normalized immutable selection source from local cache."""
        normalized_id = str(event_id or "").strip()
        if not normalized_id or len(normalized_id) > 2048:
            return None
        with self._pending_lock:
            self._prune_pending_locked()
            if self._pending:
                return None
            with self._read_snapshot() as conn:
                state = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
                row = conn.execute(
                    "SELECT * FROM outlook_calendar_events WHERE id=? AND is_cancelled=0",
                    (normalized_id,),
                ).fetchone()
        if row is None or _is_absence_notice_subject(row["subject"]):
            return None
        account = self._load_json(state["account_json"], {}) if state else {}
        payload = self._calendar_event_payload(row, account=account)
        payload["calendarSyncedAt"] = str(state["last_sync_at"] or "") if state else ""
        payload["snapshotCreatedAt"] = datetime.now(UTC).isoformat()
        return payload

    @staticmethod
    def _resolve_day_window(
        day_value: str = "",
        time_zone_name: str = "",
        start_value: str = "",
        end_value: str = "",
    ) -> tuple[date_type, str, datetime, datetime]:
        requested_zone = str(time_zone_name or "").strip()
        if requested_zone and (len(requested_zone) > 100 or not re.fullmatch(r"[A-Za-z0-9._+\-/]+", requested_zone)):
            raise ValueError("timeZone is invalid.")
        zone_label = requested_zone

        requested_day = str(day_value or "").strip()
        if requested_day:
            try:
                day = date_type.fromisoformat(requested_day)
            except ValueError as exc:
                raise ValueError("date must use YYYY-MM-DD.") from exc
            if day.isoformat() != requested_day:
                raise ValueError("date must use YYYY-MM-DD.")
        start_raw = str(start_value or "").strip()
        end_raw = str(end_value or "").strip()
        if bool(start_raw) != bool(end_raw):
            raise ValueError("start and end must be provided together.")
        if start_raw:

            def parse_boundary(raw: str) -> datetime:
                try:
                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError("start and end must be ISO-8601 timestamps.") from exc
                if parsed.tzinfo is None:
                    raise ValueError("start and end must include a UTC offset.")
                return parsed.astimezone(UTC)

            start_utc = parse_boundary(start_raw)
            end_utc = parse_boundary(end_raw)
            duration = end_utc - start_utc
            if not timedelta(hours=20) <= duration <= timedelta(hours=28):
                raise ValueError("Calendar day boundaries must span 20 to 28 hours.")
            if not zone_label:
                zone_label = "local"
            if not requested_day:
                day = start_utc.date()
            return day, zone_label, start_utc, end_utc

        # Browser callers send their DST-correct local-midnight UTC instants.
        # Never let development-machine tzdata make an explicit request behave
        # differently from the frozen Windows sidecar, which excludes tzdata.
        if requested_day or requested_zone:
            raise ValueError("start and end are required when date or timeZone is provided.")
        # Parameterless callers retain a best-effort local-today fallback.
        zone = datetime.now().astimezone().tzinfo or UTC
        day = datetime.now(zone).date()
        zone_label = zone_label or getattr(zone, "key", None) or str(zone)
        start_local = datetime.combine(day, time_type.min, tzinfo=zone)
        end_local = datetime.combine(day + timedelta(days=1), time_type.min, tzinfo=zone)
        return day, zone_label, start_local.astimezone(UTC), end_local.astimezone(UTC)

    def events_for_day(
        self,
        *,
        day_value: str = "",
        time_zone_name: str = "",
        start_value: str = "",
        end_value: str = "",
    ) -> dict[str, Any]:
        day, zone_label, start_utc, end_utc = self._resolve_day_window(
            day_value, time_zone_name, start_value, end_value
        )
        with self._pending_lock:
            self._prune_pending_locked()
            if self._pending:
                raise ValueError("Finish the Outlook sign-in before loading calendar events.")
            with self._read_snapshot() as conn:
                state = conn.execute("SELECT * FROM outlook_calendar_state WHERE id=1").fetchone()
                storage_calendar_id = self._cached_calendar_choices(state).storage_id
                rows = []
                for candidate in conn.execute(
                    """SELECT * FROM outlook_calendar_events
                       WHERE calendar_id=? AND is_cancelled=0 AND start_at<? AND end_at>?
                       ORDER BY start_at,id""",
                    (storage_calendar_id, end_utc.isoformat(), start_utc.isoformat()),
                ):
                    if _is_absence_notice_subject(candidate["subject"]):
                        continue
                    rows.append(candidate)
                    if len(rows) > 500:
                        break
        account = self._load_json(state["account_json"], {}) if state else {}
        truncated = len(rows) > 500
        items = [self._calendar_event_payload(row, account=account) for row in rows[:500]]
        return {
            "date": day.isoformat(),
            "timeZone": zone_label,
            "lastSyncAt": str(state["last_sync_at"] or "") if state else "",
            "account": account if isinstance(account, dict) and account.get("address") else None,
            "items": items,
            "truncated": truncated,
        }

    @staticmethod
    def _load_json(value: Any, fallback: Any) -> Any:
        try:
            decoded = json.loads(value) if value else fallback
            return decoded if isinstance(decoded, type(fallback)) else fallback
        except TypeError, json.JSONDecodeError:
            return fallback

    @classmethod
    def _calendar_event_payload(cls, row: Any, *, account: Any = None) -> dict[str, Any]:
        account_address = ""
        account_aliases: set[str] = set()
        if isinstance(account, dict):
            account_address = str(account.get("address") or "").strip().lower()
            raw_aliases = account.get("aliases")
            aliases = raw_aliases if isinstance(raw_aliases, list) else []
            for candidate in [account_address, *aliases]:
                normalized = str(candidate or "").strip().lower()
                if re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", normalized):
                    account_aliases.add(normalized)

        def contact(value: Any, *, attendee: bool = False) -> dict[str, Any] | None:
            if not isinstance(value, dict):
                return None
            email = value.get("emailAddress")
            if not isinstance(email, dict):
                email = value
            raw_address = email.get("address")
            if not isinstance(raw_address, str):
                return None
            address = raw_address.strip().lower()
            if not address or len(address) > 320 or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", address):
                return None
            is_current_user = address in account_aliases
            participant_identity_address = account_address if is_current_user and account_address else address
            result: dict[str, Any] = {
                "participantId": hashlib.sha256(f"{row['id']}\0{participant_identity_address}".encode()).hexdigest()[
                    :20
                ],
                "name": str(email.get("name", "")).strip()[:200],
                "address": address,
                "isCurrentUser": is_current_user,
            }
            if is_current_user:
                result["aliases"] = sorted(account_aliases)
            if attendee:
                attendee_type = str(value.get("type") or "required").strip().lower()
                if attendee_type not in {"required", "optional", "resource"}:
                    attendee_type = "required"
                status = _object_or_empty(value.get("status"))
                response = re.sub(r"[^A-Za-z]", "", str(status.get("response") or "none"))[:40]
                result["type"] = attendee_type
                result["response"] = response or "none"
            return result

        organizer = contact(cls._load_json(row["organizer_json"], {}))
        participants: list[dict[str, Any]] = []
        seen: set[str] = set()
        for attendee in cls._load_json(row["attendees_json"], []):
            item = contact(attendee, attendee=True)
            if item and item["address"] not in seen:
                seen.add(item["address"])
                participants.append(item)
        return {
            "id": row["id"],
            "subject": row["subject"],
            "start_at": row["start_at"],
            "end_at": row["end_at"],
            "join_url": row["join_url"],
            "organizer": organizer,
            "participants": participants,
            "currentUser": (
                {
                    "participantId": hashlib.sha256(f"{row['id']}\0{account_address}".encode()).hexdigest()[:20],
                    "name": str(account.get("name") or "")[:200],
                    "address": account_address,
                    "aliases": sorted(account_aliases),
                    "isCurrentUser": True,
                }
                if account_address
                else None
            ),
            "location": row["location"],
            "isAllDay": bool(row["is_all_day"]),
            "etag": row["etag"],
            "lastModifiedAt": row["updated_at"],
            "syncedAt": row["synced_at"],
        }
