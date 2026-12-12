"""Shared, opt-in duplicate contract for File and YouTube admission."""

from __future__ import annotations

import re
from datetime import datetime

from aiohttp import web

from src.data.import_identity import DuplicateCheckUnavailable, DuplicateImport

# A title can itself be a relative path, a pasted URL or a digest.
_PRIVATE_TEXT = re.compile(r"(?i)\\|/(?!\s)|www\.|[a-f0-9]{64}")


def check_requested(request: web.Request) -> bool:
    options = request.query.getall("duplicates", [])
    if not options or options == ["allow"]:
        return False
    if options == ["check"]:
        return True
    raise ValueError("Invalid duplicates option.")


def check_unavailable() -> web.Response:
    return web.json_response(
        {"code": "duplicate_check_unavailable", "message": str(DuplicateCheckUnavailable())},
        status=503,
        headers={"Cache-Control": "no-store"},
    )


def duplicate_response(match: DuplicateImport) -> web.Response:
    row = match.metadata
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", row["id"]) or _PRIVATE_TEXT.search(row["id"]):
        return check_unavailable()
    # Older titles and YouTube duration labels may originate in client metadata.
    # Never use a preview, filename path or video URL as a display fallback.
    title = row["title"].strip()
    if not title or _PRIVATE_TEXT.search(title):
        title = "YouTube" if row["type"] == "youtube" else "File"
    duration = row["duration"]
    if not re.fullmatch(r"(?:\d{1,5}:)?\d{1,3}:\d{2}", duration):
        duration = "--:--"
    date = row["date"]
    try:
        created = datetime.fromisoformat(row["createdAt"])
        if created.date() != datetime.now(created.tzinfo).date():
            date = created.date().isoformat()
    except ValueError:
        pass
    return web.json_response(
        {
            "duplicate": {
                "id": row["id"],
                "type": row["type"],
                "status": row["status"],
                "title": title[:500],
                "date": "" if _PRIVATE_TEXT.search(date) else date[:64],
                "duration": duration,
            }
        },
        status=409,
        headers={"Cache-Control": "no-store"},
    )
