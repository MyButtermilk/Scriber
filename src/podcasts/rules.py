"""Local episode eligibility shared by the preview and future feed discoveries."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import Any

from src.podcasts.feeds import PodcastError


def title_key(value: str) -> str:
    # SQLite's built-in lower() and NOCASE only fold ASCII.
    # For pure-ASCII strings, NFC normalization is a no-op and lower() equals casefold().
    if value.isascii():
        return value.lower()
    return unicodedata.normalize("NFC", value).casefold()


def _terms(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 12:
        raise PodcastError("Use up to 12 title terms per field.")
    terms = []
    for term in value:
        term = term.strip() if isinstance(term, str) else ""
        if not 1 <= len(term) <= 64 or not term.isprintable():
            raise PodcastError("Provide a title term of 1 to 64 characters per line.")
        terms.append(term)
    return tuple(terms)


@dataclass(frozen=True, slots=True)
class PodcastRules:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    max_duration_minutes: int | None = None

    @classmethod
    def parse(cls, value: object) -> PodcastRules:
        if not isinstance(value, dict) or set(value) != {"include", "exclude", "maxDurationMinutes"}:
            raise PodcastError("Provide all podcast rule fields.")
        limit = value["maxDurationMinutes"]
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 1440):
            raise PodcastError("Provide a whole minute limit from 1 to 1440 or no limit.")
        return cls(_terms(value["include"]), _terms(value["exclude"]), limit)

    @classmethod
    def stored(cls, raw: str) -> PodcastRules | None:
        if raw == "{}":
            return cls()
        try:
            return cls.parse(json.loads(raw))
        except ValueError, TypeError, RecursionError:
            # Unknown or damaged settings must never authorize paid processing.
            return None

    def payload(self) -> dict[str, Any]:
        return {
            "include": list(self.include),
            "exclude": list(self.exclude),
            "maxDurationMinutes": self.max_duration_minutes,
        }

    def reason(self, title: str, duration_seconds: int | None, *, hold: str = "") -> str:
        if self.include or self.exclude:
            key = title_key(title)
            if any(title_key(term) in key for term in self.exclude):
                return "excluded"
            if hold == "unknown_title" or not title.strip():
                return "unknown_title"
            if self.include and not any(title_key(term) in key for term in self.include):
                return "no_match"
        if self.max_duration_minutes is not None:
            if type(duration_seconds) is not int or duration_seconds <= 0:
                return "unknown_duration"
            if duration_seconds > self.max_duration_minutes * 60:
                return "too_long"
        # A missing/truncated title only matters if a title rule is active.
        return "match" if hold in ("", "unknown_title") else "uncertain_identity"
