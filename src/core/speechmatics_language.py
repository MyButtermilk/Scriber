"""Speechmatics language selection, also used before the lazy Pipecat import."""

import os
import re

# These are language packs, not regional variants such as de_DE.
SPEECHMATICS_LANGUAGE_PACKS = frozenset({"ar_en", "en_ms", "cmn_en", "cmn_en_ms_ta", "en_ta"})


def speechmatics_language(language: str | None, *, frozen: bool = False) -> str:
    """Apply the optional installation default once, before freezing a request."""
    selected = str(language or "").strip()
    if selected and selected.lower() != "auto":
        return selected.lower() if selected.lower() in SPEECHMATICS_LANGUAGE_PACKS else selected
    if not frozen:
        # A default becomes part of the persisted route and diagnostics. Only
        # admit language codes, never arbitrary environment contents.
        default = os.getenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "").strip().lower()
        if default in SPEECHMATICS_LANGUAGE_PACKS or re.fullmatch(r"[a-z]{2,3}(?:[-_](?:[a-z]{2}|[0-9]{3}))?", default):
            return default
    return "auto"
