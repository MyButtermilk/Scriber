"""Provider-independent text assembly. Adapters keep their own field and limit policies."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from itertools import groupby
from operator import itemgetter
from typing import Any

_VOCAB_TERM = re.compile(r"[^,\n;]+")


def vocabulary_terms(value: str, *, limit: int, max_words: int | None = None) -> list[str]:
    """Keep the first spelling of each term and stop scanning at the provider's limit."""
    terms: dict[str, str] = {}
    for match in _VOCAB_TERM.finditer(str(value or "")):
        words = match.group().split()
        if not words or (max_words is not None and len(words) > max_words):
            continue
        term = " ".join(words)
        terms.setdefault(term.casefold(), term)
        if len(terms) >= limit:
            break
    return list(terms.values())


def records(value: object) -> Iterator[dict[str, Any]]:
    """Read the object entries in a JSON array without copying the array."""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def first_record(value: object) -> dict[str, Any]:
    """Only the first channel or alternative represents the selected transcript."""
    return value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else {}


def speaker_blocks(segments: Iterable[tuple[str | None, str]]) -> str:
    """Merge contiguous speech, numbering speakers on first appearance. None stays unlabeled."""
    numbers: dict[str, int] = {}
    lines = []
    for speaker, group in groupby(segments, key=itemgetter(0)):
        text = " ".join(part for _, part in group)
        if speaker is not None:
            number = numbers.setdefault(speaker, len(numbers) + 1)
            text = f"[Speaker {number}]: {text}"
        lines.append(text)
    return "\n\n".join(lines)


def format_utterances(
    utterances: list[dict[str, Any]],
    *,
    unknown_speaker: str = "",
    transcript_fallback: bool = False,
    strip_speaker: bool = True,
) -> str:
    """Keep utterances separate, including adjacent ones from the same speaker."""
    numbers: dict[str, int] = {}
    lines = []
    for item in records(utterances):
        raw = item.get("text")
        if not raw and transcript_fallback:
            raw = item.get("transcript")
        text = str(raw or "").strip()
        if not text:
            continue
        speaker = item.get("speaker")
        key = str(speaker) if speaker is not None else ""
        key = (key.strip() if strip_speaker else key) or unknown_speaker
        if key:
            number = numbers.setdefault(key, len(numbers) + 1)
            text = f"[Speaker {number}]: {text}"
        lines.append(text)
    return "\n\n".join(lines)


def transcript_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
    formatter: Callable[[list[dict[str, Any]]], str],
    text_fields: tuple[str, ...] = ("text",),
) -> str:
    """Use the preferred representation when present, computing the fallback at most once."""
    utterances = payload.get("utterances")
    if prefer_speaker_labels and isinstance(utterances, list):
        formatted = formatter(utterances)
        if formatted:
            return formatted
    for field in text_fields:
        text = str(payload.get(field) or "").strip()
        if text:
            return text
    if not prefer_speaker_labels and isinstance(utterances, list):
        return formatter(utterances)
    return ""
