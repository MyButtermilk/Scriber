from __future__ import annotations

import json
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Sequence
from difflib import SequenceMatcher
from itertools import pairwise
from operator import attrgetter
from pathlib import Path

from src.local_polishing.safety_anchors import (  # noqa: F401
    _ACOUSTIC_FILLER_WORDS,
    _AMOUNT,
    _CLAUSE_BREAK,
    _CRITICAL_LITERAL,
    _DIGIT_LIST_ITEM,
    _ECLI_REFERENCE,
    _FILLER_WORDS,
    _FORMAT_COMMAND_COPULAS,
    _FORMAT_COMMAND_LINE_GUARDS,
    _FORMAT_COMMAND_NOUN_GUARDS,
    _GERMAN_CARDINALS,
    _GERMAN_MONTHS,
    _GERMAN_ORDINALS,
    _GRAMMAR_INSERTION_WORDS,
    _INLINE_TAGS,
    _LEGAL_REFERENCE,
    _LEGAL_REFERENCE_PART,
    _LEGAL_REFERENCE_PREFIX,
    _MARKER,
    _MODALITY,
    _NAME_ROLES,
    _NORM,
    _NUMBER,
    _NUMERIC_OR_WORD,
    _PAUSED_FILLER_SEQUENCES,
    _PLAIN_BOILERPLATE,
    _PLAIN_BRACKET_LABEL,
    _PLAIN_CONTROL_MARKUP,
    _PLAIN_OUTER_QUOTES,
    _PLAIN_OUTER_XML,
    _PLAIN_WRAPPER_LABEL,
    _POLARITY,
    _REVIEWED_LEXICAL_EQUIVALENTS,
    _ROLE_CONTEXT_EXEMPT,
    _SEMANTIC_FORMS,
    _SPELLED_INITIALISM,
    _SPOKEN_COURT_ROMAN,
    _SPOKEN_INLINE_FORMAT_COMMAND,
    _SPOKEN_LEGAL_REFERENCE_PREFIX,
    _SPOKEN_LINE_BREAK_COMMAND,
    _SPOKEN_LIST_ITEM,
    _SPOKEN_LIST_ITEM_VALUES,
    _SPOKEN_NAME_ROLES,
    _SPOKEN_TERMINAL_FORMAT_COMMAND,
    _STANDARD_UST_ID,
    _TAG,
    _TEXT_TAGS,
    _UNIT,
    _UNIT_CANONICAL,
    _UNIT_WORDS,
    _WORD,
    _YEAR_CONTEXT_CONNECTORS,
    _YEAR_CONTEXT_WORDS,
    ProtectedTranscript,
    SafetyError,
    _BoundSemanticAnchor,
    _break_between,
    _clause_breaks,
    _compose_german_number_run,
    _digit_kind,
    _digit_list_item_ranges,
    _digit_values,
    _explicit_filler_ranges,
    _FormatCommandAnchor,
    _german_number_value,
    _german_ordinal_value,
    _has_clause_break,
    _has_explicit_year_context,
    _integer_components,
    _legal_reference_anchors,
    _legal_reference_mentions,
    _legal_reference_ranges,
    _LegalReferenceMention,
    _LexicalMention,
    _list_item_anchors,
    _literal_number_format_bindings,
    _literal_zero_signature,
    _next_legal_number,
    _normalize_word,
    _NumberMention,
    _render_unambiguous_spoken_legal_references,
    _same_clause,
    _scanned_once,
    _self_correction_ranges,
    _semantic_anchors,
    _semantic_number_anchors,
    _semantic_number_mentions,
    _Spans,
    _unit_anchors,
    _unit_mentions,
    _UnitMention,
    _valid_date_values,
    _valid_time_values,
    _without_explicit_fillers,
    _without_self_corrections,
    remember_scans,
)


def _roman_numeral(value: int) -> str:
    parts: list[str] = []
    remainder = value
    for amount, numeral in ((10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while remainder >= amount:
            parts.append(numeral)
            remainder -= amount
    return "".join(parts)


def _render_spelled_initialisms(text: str) -> str:
    return _SPELLED_INITIALISM.sub(
        lambda match: "".join(match.group("letters").split()),
        text,
    )


def _render_standard_abbreviations(text: str) -> str:
    return _STANDARD_UST_ID.sub("USTIDNR", text)


def _render_spoken_court_roman(text: str) -> str:
    def replacement(match: re.Match[str]) -> str:
        value = _german_number_value(match.group("number"))
        if value is None or not 1 <= value <= 20:
            return match.group(0)
        return f"{match.group('prefix')}{_roman_numeral(value)} {match.group('division')}"

    return _SPOKEN_COURT_ROMAN.sub(replacement, text)


def _without_exact_word_repetitions(text: str) -> str:
    """Remove an immediately repeated, non-numeric word or phrase.

    The repetition must be contiguous apart from whitespace or a spoken-pause
    delimiter.  Sentence boundaries, line breaks, numbers, and units are never
    crossed or deduplicated.
    """

    output = text
    while True:
        words = list(_WORD.finditer(output))
        normalized = [_normalize_word(match.group(0)) for match in words]
        selected: tuple[int, int] | None = None
        for second_start in range(1, len(words)):
            max_width = min(8, second_start, len(words) - second_start)
            for width in range(max_width, 0, -1):
                first_start = second_start - width
                if normalized[first_start:second_start] != normalized[second_start : second_start + width]:
                    continue
                sequence = normalized[first_start:second_start]
                if any(
                    (_german_number_value(word) is not None and word not in {"ein", "eine", "einen", "einem", "einer"})
                    or word in _UNIT_WORDS
                    for word in sequence
                ):
                    continue
                separator = output[words[second_start - 1].end() : words[second_start].start()]
                if re.fullmatch(r"[ \t,;:—–-]*", separator) is None:
                    continue
                selected = (words[second_start].start(), words[second_start + width - 1].end())
                break
            if selected is not None:
                break
        if selected is None:
            return output
        start, end = selected
        output = f"{output[:start]}{output[end:]}"


def _without_bound_contextual_list_connectives(source: str, candidate: str) -> str:
    """Remove ``sowie`` only where the candidate proves a bullet boundary."""

    bullet = re.compile(r"(?m)^[ \t]*-[ \t]+(?P<body>\S[^\r\n]*)[ \t]*$")
    bullet_lines = list(bullet.finditer(candidate))
    boundaries: set[tuple[str, str]] = set()
    for left, right in pairwise(bullet_lines):
        if candidate[left.end() : right.start()].strip():
            continue
        left_words = _WORD.findall(left.group("body"))
        right_words = _WORD.findall(right.group("body"))
        if left_words and right_words:
            boundaries.add((_normalize_word(left_words[-1]), _normalize_word(right_words[0])))
    if not boundaries:
        return source

    words = list(_WORD.finditer(source))
    removals: list[tuple[int, int]] = []
    for index, word in enumerate(words):
        if _normalize_word(word.group(0)) != "sowie" or index == 0 or index + 1 >= len(words):
            continue
        boundary = (
            _normalize_word(words[index - 1].group(0)),
            _normalize_word(words[index + 1].group(0)),
        )
        if boundary not in boundaries:
            continue
        clause_start = source.rfind(":", max(0, word.start() - 1000), word.start())
        if clause_start < 0 or ";" not in source[clause_start : word.start()]:
            continue
        removals.append((word.start(), word.end()))
    output = source
    for start, end in reversed(removals):
        output = f"{output[:start]}{output[end:]}"
    return output


def _spoken_format_command_plan(text: str) -> tuple[str, tuple[_FormatCommandAnchor, ...]]:
    anchors: list[_FormatCommandAnchor] = []

    def surrounding_words(value: str, match: re.Match[str]) -> tuple[str, str, int, int]:
        before = list(_WORD.finditer(value, 0, match.start()))
        after = _WORD.search(value, match.end())
        left = _normalize_word(before[-1].group(0)) if before else ""
        right = _normalize_word(after.group(0)) if after is not None else ""
        return (
            left,
            right,
            sum(_normalize_word(item.group(0)) == left for item in before) - 1 if left else -1,
            sum(_normalize_word(item.group(0)) == right for item in _WORD.finditer(value, 0, after.end())) - 1
            if after is not None
            else -1,
        )

    def line_break_replacement(match: re.Match[str]) -> str:
        left, right, left_occurrence, right_occurrence = surrounding_words(text, match)
        command = " ".join(_normalize_word(match.group("command")).split())
        if (
            not left
            or not right
            or left in _FORMAT_COMMAND_LINE_GUARDS
            or right in _FORMAT_COMMAND_COPULAS
            or (command == "absatz" and _german_number_value(right) is not None)
        ):
            return match.group(0)
        mark = "\n\n" if "absatz" in command else "\n"
        anchors.append(_FormatCommandAnchor("line_break", left, right, mark, left_occurrence, right_occurrence))
        return mark

    rendered = _SPOKEN_LINE_BREAK_COMMAND.sub(line_break_replacement, text)

    def inline_replacement(match: re.Match[str]) -> str:
        left, right, left_occurrence, right_occurrence = surrounding_words(rendered, match)
        if (
            left in _FORMAT_COMMAND_NOUN_GUARDS
            or right in _FORMAT_COMMAND_COPULAS
            or (
                (_german_number_value(left) is not None or _NUMBER.fullmatch(left))
                and (_german_number_value(right) is not None or _NUMBER.fullmatch(right))
            )
        ):
            return match.group(0)
        anchors.append(_FormatCommandAnchor("punctuation", left, right, ",", left_occurrence, right_occurrence))
        return ","

    rendered = _SPOKEN_INLINE_FORMAT_COMMAND.sub(inline_replacement, rendered)
    terminal = _SPOKEN_TERMINAL_FORMAT_COMMAND.search(rendered)
    if terminal is None:
        return rendered, tuple(anchors)
    before = list(_WORD.finditer(rendered, 0, terminal.start()))
    left = _normalize_word(before[-1].group(0)) if before else ""
    if left in _FORMAT_COMMAND_NOUN_GUARDS:
        return rendered, tuple(anchors)
    punctuation = {"punkt": ".", "fragezeichen": "?", "ausrufezeichen": "!"}
    mark = punctuation[_normalize_word(terminal.group("command"))]
    left_occurrence = sum(_normalize_word(item.group(0)) == left for item in before) - 1 if left else -1
    anchors.append(_FormatCommandAnchor("terminal", left, "", mark, left_occurrence, -1))
    return f"{rendered[: terminal.start()]}{mark}", tuple(anchors)


def _render_unambiguous_spoken_format_commands(text: str) -> str:
    return _spoken_format_command_plan(text)[0]


@_scanned_once
def _semantic_lemma(value: str) -> str:
    normalized = _normalize_word(value)
    return _SEMANTIC_FORMS.get(normalized, normalized)


def _meaningful_word_mentions(text: str, excluded_ranges: tuple[tuple[int, int], ...]) -> tuple[_LexicalMention, ...]:
    excluded = _Spans(excluded_ranges)
    result: list[_LexicalMention] = []
    for match in _WORD.finditer(text):
        if excluded.overlap(match.start(), match.end()):
            continue
        normalized = _normalize_word(match.group(0))
        if normalized in _SPOKEN_LIST_ITEM_VALUES or match.group(0).isdecimal():
            continue
        result.append(_LexicalMention(match.group(0), normalized, match.start(), match.end()))
    return tuple(result)


def _context_words(
    words: tuple[_LexicalMention, ...],
    breaks: tuple[int, ...],
    start: int,
    end: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return up to two content words before and one after, within the clause."""

    left: list[str] = []
    for index in range(bisect_right(words, start, key=attrgetter("end")) - 1, -1, -1):
        item = words[index]
        if len(left) == 2 or _break_between(breaks, item.end, start):
            break
        if item.normalized not in _ROLE_CONTEXT_EXEMPT:
            left.append(_semantic_lemma(item.normalized))
    right: list[str] = []
    for index in range(bisect_left(words, end, key=attrgetter("start")), len(words)):
        item = words[index]
        if right or _break_between(breaks, end, item.start):
            break
        if item.normalized not in _ROLE_CONTEXT_EXEMPT:
            right.append(_semantic_lemma(item.normalized))
    return tuple(reversed(left)), tuple(right)


def _bound_anchor_kind(mentions: tuple[_NumberMention, ...], unit: str | None) -> str:
    values = tuple(value for mention in mentions for value in mention.values)
    if unit == "time":
        valid = _valid_time_values(values) and all(mention.kind != "invalid" for mention in mentions)
        return "time" if valid else "invalid"
    if unit is not None:
        return "number" if mentions and all(mention.kind == "number" for mention in mentions) else "invalid"
    if len(mentions) == 1:
        return mentions[0].kind
    return "invalid"


def _bound_semantic_anchors(text: str) -> tuple[_BoundSemanticAnchor, ...]:
    numbers = list(_semantic_number_mentions(text))
    units = list(_unit_mentions(text))
    consumed: set[int] = set()
    raw: list[tuple[int, int, tuple[str, ...], str | None, tuple[_NumberMention, ...]]] = []
    for unit in units:
        before = [
            (index, mention)
            for index, mention in enumerate(numbers)
            if index not in consumed
            and mention.end <= unit.start
            and unit.start - mention.end <= 48
            and _same_clause(text, mention.end, unit.start)
        ]
        after = [
            (index, mention)
            for index, mention in enumerate(numbers)
            if index not in consumed
            and mention.start >= unit.end
            and mention.start - unit.end <= 32
            and _same_clause(text, unit.end, mention.start)
        ]
        chosen: list[tuple[int, _NumberMention]] = []
        if before:
            chosen.append(before[-1])
        elif after:
            chosen.append(after[0])
        if unit.unit == "time" and chosen:
            first_index, first = chosen[0]
            if len(first.values) == 1 and after and after[0][0] != first_index:
                chosen.append(after[0])
        for index, _mention in chosen:
            consumed.add(index)
        values = tuple(value for _index, mention in chosen for value in mention.values)
        anchor_start = min([unit.start, *(mention.start for _index, mention in chosen)])
        anchor_end = max([unit.end, *(mention.end for _index, mention in chosen)])
        raw.append((anchor_start, anchor_end, values, unit.unit, tuple(mention for _index, mention in chosen)))
    for index, mention in enumerate(numbers):
        if index not in consumed:
            raw.append((mention.start, mention.end, mention.values, None, (mention,)))
    all_ranges = tuple((start, end) for start, end, _values, _unit, _mentions in raw) + _legal_reference_ranges(text)
    words = _meaningful_word_mentions(text, all_ranges)
    breaks = _clause_breaks(text, all_ranges)
    anchors: list[_BoundSemanticAnchor] = []
    for start, end, values, unit, mentions in sorted(raw):
        left, right = _context_words(words, breaks, start, end)
        anchors.append(
            _BoundSemanticAnchor(
                start,
                end,
                values,
                unit,
                left,
                right,
                _bound_anchor_kind(mentions, unit),
                mentions,
            )
        )
    return tuple(anchors)


def _repair_role(anchor: _BoundSemanticAnchor) -> tuple[str, str | None, tuple[str, ...], tuple[str, ...]]:
    return (anchor.kind, anchor.unit, anchor.left_context, anchor.right_context)


def _format_date_digits(raw: str, values: tuple[str, ...]) -> str | None:
    match = re.fullmatch(r"([0-9]{1,2})([./-])([0-9]{1,2})\2([0-9]{4})", raw)
    components = _integer_components(values)
    if match is None or components is None or not _valid_date_values(values):
        return None
    widths = (len(match.group(1)), len(match.group(3)), len(match.group(4)))
    rendered: list[str] = []
    for component, width in zip(components, widths, strict=True):
        digits = str(component)
        if len(digits) > width:
            return None
        rendered.append(digits.zfill(width))
    return match.group(2).join(rendered)


def _format_time_digits(raw: str, values: tuple[str, ...], value_offset: int) -> str | None:
    components = _integer_components(values)
    if components is None:
        return None
    colon = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?", raw)
    if colon is not None:
        if value_offset != 0 or not _valid_time_values(values):
            return None
        widths = tuple(len(group) for group in colon.groups() if group is not None)
        if len(widths) != len(components):
            return None
        rendered: list[str] = []
        for component, width in zip(components, widths, strict=True):
            digits = str(component)
            if len(digits) > width:
                return None
            rendered.append(digits.zfill(width))
        return ":".join(rendered)
    if len(components) != 1 or re.fullmatch(r"[0-9]{1,2}", raw) is None:
        return None
    if value_offset == 0:
        if not 0 <= components[0] <= 23:
            return None
    elif not 0 <= components[0] <= 59:
        return None
    digits = str(components[0])
    if len(digits) > len(raw):
        return None
    return digits.zfill(len(raw))


def _format_number_digits(raw: str, values: tuple[str, ...], unit: str | None) -> str | None:
    if len(values) != 1:
        return None
    value = values[0]
    plain = re.fullmatch(r"[0-9]+", raw)
    if plain is not None:
        if re.fullmatch(r"[0-9]+", value) is None or (len(raw) > 1 and raw.startswith("0")):
            return None
        if unit is None and len(value) > 6:
            return None
        return str(int(value))
    grouped = re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+", raw)
    if grouped is not None:
        if re.fullmatch(r"[0-9]+", value) is None:
            return None
        rendered = f"{int(value):,}".replace(",", ".")
        return rendered if "." in rendered else None
    decimal = re.fullmatch(r"([0-9]+),([0-9]+)", raw)
    if decimal is None:
        return None
    source_decimal = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
    if source_decimal is None or (len(decimal.group(1)) > 1 and decimal.group(1).startswith("0")):
        return None
    scale = len(decimal.group(2))
    fraction = source_decimal.group(2)
    if len(fraction) > scale:
        return None
    return f"{int(source_decimal.group(1))},{fraction.ljust(scale, '0')}"


def _format_numeric_mention(
    raw: str,
    values: tuple[str, ...],
    *,
    kind: str,
    unit: str | None,
    value_offset: int,
) -> str | None:
    if kind == "date":
        return _format_date_digits(raw, values)
    if kind == "time":
        return _format_time_digits(raw, values, value_offset)
    if kind == "number":
        return _format_number_digits(raw, values, unit)
    return None


@remember_scans()
def repair_unambiguous_numeric_anchors(source: str, candidate: str) -> str:
    """Repair only digit-valued candidate anchors whose source role is unique.

    The operation is deliberately all-or-nothing.  Every anchor is matched in
    order by exact kind, unit, and local role before any replacement is made;
    an ambiguous or unformattable mismatch fails through ``SafetyError``.
    """

    source_anchors = _bound_semantic_anchors(source)
    candidate_anchors = _bound_semantic_anchors(candidate)
    if len(source_anchors) != len(candidate_anchors):
        raise SafetyError("changed_number")
    mismatches = [
        index
        for index, (source_anchor, candidate_anchor) in enumerate(zip(source_anchors, candidate_anchors, strict=True))
        if source_anchor.values != candidate_anchor.values
    ]
    if not mismatches:
        return candidate
    # Literal source numbers travel through protected placeholders.  Once the
    # placeholders have been restored their provenance is no longer visible,
    # so mixing such literals with a repair could mask a moved placeholder.
    if any(
        _NUMBER.fullmatch(source[mention.start : mention.end]) is not None
        for anchor in source_anchors
        for mention in anchor.mentions
    ):
        raise SafetyError("changed_number")

    for source_anchor, candidate_anchor in zip(source_anchors, candidate_anchors, strict=True):
        if source_anchor.unit != candidate_anchor.unit:
            raise SafetyError("changed_unit")
        if (
            source_anchor.kind != candidate_anchor.kind
            or source_anchor.kind == "invalid"
            or len(source_anchor.values) != len(candidate_anchor.values)
        ):
            raise SafetyError("changed_number")
        if _repair_role(source_anchor) != _repair_role(candidate_anchor):
            raise SafetyError("changed_number_role")

    source_roles = Counter(_repair_role(anchor) for anchor in source_anchors)
    candidate_roles = Counter(_repair_role(anchor) for anchor in candidate_anchors)
    if any(count != 1 for count in source_roles.values()) or any(count != 1 for count in candidate_roles.values()):
        raise SafetyError("changed_number_role")

    replacements: list[tuple[int, int, str]] = []
    for index in mismatches:
        source_anchor = source_anchors[index]
        candidate_anchor = candidate_anchors[index]
        if not source_anchor.mentions or not all(mention.repairable_source for mention in source_anchor.mentions):
            raise SafetyError("changed_number")
        offset = 0
        for mention in candidate_anchor.mentions:
            raw = candidate[mention.start : mention.end]
            if _NUMBER.fullmatch(raw) is None:
                raise SafetyError("changed_number")
            width = len(mention.values)
            source_values = source_anchor.values[offset : offset + width]
            if len(source_values) != width:
                raise SafetyError("changed_number")
            replacement = _format_numeric_mention(
                raw,
                source_values,
                kind=candidate_anchor.kind,
                unit=candidate_anchor.unit,
                value_offset=offset,
            )
            if replacement is None:
                raise SafetyError("changed_number")
            if replacement != raw:
                replacements.append((mention.start, mention.end, replacement))
            offset += width
        if offset != len(source_anchor.values):
            raise SafetyError("changed_number")

    repaired = candidate
    previous_start = len(candidate) + 1
    for start, end, replacement in sorted(replacements, reverse=True):
        if end > previous_start:
            raise SafetyError("changed_number")
        repaired = f"{repaired[:start]}{replacement}{repaired[end:]}"
        previous_start = start

    repaired_anchors = _bound_semantic_anchors(repaired)
    if len(source_anchors) != len(repaired_anchors):
        raise SafetyError("changed_number")
    for source_anchor, repaired_anchor in zip(source_anchors, repaired_anchors, strict=True):
        if source_anchor.values != repaired_anchor.values:
            raise SafetyError("changed_number")
        if source_anchor.unit != repaired_anchor.unit:
            raise SafetyError("changed_unit")
        if _repair_role(source_anchor) != _repair_role(repaired_anchor):
            raise SafetyError("changed_number_role")
    return repaired


_SEMANTIC_LEMMAS = frozenset(_SEMANTIC_FORMS.values())


def _tokens_equivalent(left: str, right: str) -> bool:
    left_normalized = _semantic_lemma(left)
    right_normalized = _semantic_lemma(right)
    if left_normalized == right_normalized:
        return True
    if left_normalized in _SEMANTIC_LEMMAS or right_normalized in _SEMANTIC_LEMMAS:
        return False
    return frozenset({left_normalized, right_normalized}) in _REVIEWED_LEXICAL_EQUIVALENTS


def _validate_bound_spoken_format_commands(source: str, candidate: str) -> None:
    _, anchors = _spoken_format_command_plan(source)
    if not anchors:
        return
    words = list(_WORD.finditer(candidate))
    for anchor in anchors:
        if anchor.kind == "terminal":
            if not candidate.rstrip().endswith(anchor.mark):
                raise SafetyError("changed_format_command")
            continue
        left_matches = [word for word in words if _tokens_equivalent(word.group(0), anchor.left)]
        right_matches = [word for word in words if _tokens_equivalent(word.group(0), anchor.right)]
        if (
            anchor.left_occurrence < 0
            or anchor.right_occurrence < 0
            or anchor.left_occurrence >= len(left_matches)
            or anchor.right_occurrence >= len(right_matches)
        ):
            raise SafetyError("changed_format_command")
        left = left_matches[anchor.left_occurrence]
        right = right_matches[anchor.right_occurrence]
        if left.end() > right.start():
            raise SafetyError("changed_format_command")
        between = candidate[left.end() : right.start()]
        if anchor.kind == "line_break":
            matched = "\n" in between
            if anchor.mark == "\n\n":
                matched = re.search(r"\n\s*\n", between) is not None
        else:
            matched = anchor.mark in between
        if not matched:
            raise SafetyError("changed_format_command")


def _validate_positioned_semantic_anchors(source: str, candidate: str) -> None:
    if _semantic_number_anchors(source) != _semantic_number_anchors(candidate):
        raise SafetyError("changed_number")
    source_zeroes, source_pluses = _literal_number_format_bindings(source)
    candidate_zeroes, candidate_pluses = _literal_number_format_bindings(candidate)
    if source_pluses != candidate_pluses:
        raise SafetyError("changed_number")
    for position, source_signature in source_zeroes.items():
        candidate_signature = candidate_zeroes.get(position)
        if candidate_signature is None:
            if any(source_signature):
                raise SafetyError("changed_number")
            continue
        if source_signature != candidate_signature:
            raise SafetyError("changed_number")
    source_units = tuple(mention.unit for mention in _unit_mentions(source))
    candidate_units = tuple(mention.unit for mention in _unit_mentions(candidate))
    if source_units != candidate_units:
        raise SafetyError("changed_unit")


def _named_role_anchors(text: str) -> tuple[tuple[str, str], ...]:
    words = list(_WORD.finditer(text))
    anchors: list[tuple[str, str]] = []
    for index, match in enumerate(words[:-1]):
        role = _normalize_word(match.group(0)).rstrip(".")
        if role not in _NAME_ROLES:
            continue
        name = words[index + 1].group(0)
        if not name[:1].isupper() and role not in _SPOKEN_NAME_ROLES:
            continue
        anchors.append((role, _normalize_word(name)))
    for match in re.finditer(r"(?m)^\s*([A-ZÄÖÜ][\wÄÖÜäöüß.-]{1,63})\s*:", text):
        anchors.append(("speaker", _normalize_word(match.group(1))))
    return tuple(anchors)


def _local_operator_anchors(text: str, pattern: re.Pattern[str]) -> tuple[tuple[str, str, str, bool, bool], ...]:
    words = _lexical_mentions(text)
    anchors: list[tuple[str, str, str, bool, bool]] = []
    for match in pattern.finditer(text):
        before = [item for item in words if item.end <= match.start()][-2:]
        after = [item for item in words if item.start >= match.end()][:2]
        left_mention = before[-1] if before else None
        right_mention = after[0] if after else None
        left = _semantic_lemma(left_mention.normalized) if left_mention is not None else ""
        right = _semantic_lemma(right_mention.normalized) if right_mention is not None else ""
        left_same_clause = left_mention is not None and not _has_clause_break(text, left_mention.end, match.start())
        right_same_clause = right_mention is not None and not _has_clause_break(text, match.end(), right_mention.start)
        anchors.append(
            (
                _semantic_lemma(match.group(0)),
                left,
                right,
                left_same_clause,
                right_same_clause,
            )
        )
    return tuple(anchors)


_SENTENCE_ABBREVIATIONS = frozenset(
    {
        "abs",
        "art",
        "b",
        "bzw",
        "ca",
        "d",
        "dr",
        "etc",
        "ggf",
        "h",
        "lit",
        "nr",
        "prof",
        "s",
        "u",
        "usw",
        "vgl",
        "z",
    }
)


def _sentence_type_marks(text: str) -> tuple[tuple[int, str], ...]:
    excluded_ranges = (
        tuple(match.span() for match in _NUMBER.finditer(text))
        + _legal_reference_ranges(text)
        + tuple(match.span() for match in _CRITICAL_LITERAL.finditer(text))
    )
    excluded = _Spans(excluded_ranges)
    words = list(_WORD.finditer(text))
    result: list[tuple[int, str]] = []
    for match in re.finditer(r"[.!?]", text):
        if excluded.overlap(match.start(), match.end()):
            continue
        if match.group(0) == ".":
            preceding = bisect_right(words, match.start(), key=lambda word: word.end())
            if preceding and _normalize_word(words[preceding - 1].group(0)) in _SENTENCE_ABBREVIATIONS:
                continue
        result.append((match.start(), match.group(0)))
    return tuple(result)


def _sentence_type_anchors(
    text: str,
) -> tuple[tuple[str, str, int, int, tuple[str, ...]], ...]:
    words = _lexical_mentions(text)
    grouped: dict[tuple[str, str, int, int], list[str]] = {}
    for position, mark in _sentence_type_marks(text):
        before = [item for item in words if item.end <= position]
        after = [item for item in words if item.start > position]
        left_mention = before[-1] if before else None
        right_mention = after[0] if after else None
        left = left_mention.normalized if left_mention is not None else ""
        right = right_mention.normalized if right_mention is not None else ""
        left_occurrence = sum(item.normalized == left for item in before) - 1 if left else -1
        right_occurrence = (
            sum(
                item.normalized == right
                for item in words
                if right_mention is not None and item.start <= right_mention.start
            )
            - 1
            if right
            else -1
        )
        grouped.setdefault((left, right, left_occurrence, right_occurrence), []).append(mark)
    return tuple((*key, tuple(marks)) for key, marks in grouped.items())


def _validate_explicit_sentence_types(source: str, candidate: str) -> None:
    candidate_words = _lexical_mentions(candidate)
    candidate_marks = _sentence_type_marks(candidate)
    for left, right, left_occurrence, right_occurrence, source_marks in _sentence_type_anchors(source):
        left_matches = [item for item in candidate_words if _tokens_equivalent(item.normalized, left)] if left else []
        right_matches = (
            [item for item in candidate_words if _tokens_equivalent(item.normalized, right)] if right else []
        )
        if left and (left_occurrence < 0 or left_occurrence >= len(left_matches)):
            continue
        if right and (right_occurrence < 0 or right_occurrence >= len(right_matches)):
            continue
        gap_start = left_matches[left_occurrence].end if left else 0
        gap_end = right_matches[right_occurrence].start if right else len(candidate)
        if gap_start > gap_end:
            continue
        observed = tuple(mark for position, mark in candidate_marks if gap_start <= position < gap_end)
        if tuple(mark for mark in observed if mark in "?!") != tuple(mark for mark in source_marks if mark in "?!"):
            raise SafetyError("changed_sentence_type")
        if observed and (len(observed) < len(source_marks) or observed[-len(source_marks) :] != source_marks):
            raise SafetyError("changed_sentence_type")


_SEMANTIC_SYMBOL_LITERALS = frozenset({"#", "@", "&", "*", "/", "\\", "§", "%", "‰", "°", "²", "³", "€", "$", "£"})


def _unbound_semantic_symbols(text: str) -> tuple[str, ...]:
    bound_ranges = tuple(
        [
            *((mention.start, mention.end) for mention in _semantic_number_mentions(text)),
            *((mention.start, mention.end) for mention in _unit_mentions(text)),
            *_legal_reference_ranges(text),
            *(match.span() for match in _CRITICAL_LITERAL.finditer(text)),
        ]
    )
    return tuple(
        character
        for index, character in enumerate(text)
        if (unicodedata.category(character).startswith("S") or character in _SEMANTIC_SYMBOL_LITERALS)
        and not any(start <= index < end for start, end in bound_ranges)
    )


def _validate_unbound_semantic_symbols(source: str, candidate: str) -> None:
    source_symbols = _unbound_semantic_symbols(source)
    candidate_symbols = _unbound_semantic_symbols(candidate)
    if source_symbols == candidate_symbols:
        return
    if Counter(candidate_symbols) - Counter(source_symbols):
        raise SafetyError("content_addition")
    if Counter(source_symbols) - Counter(candidate_symbols):
        raise SafetyError("content_loss")
    raise SafetyError("changed_semantic_symbol")


@_scanned_once
def _lexical_mentions(text: str) -> tuple[_LexicalMention, ...]:
    semantic_ranges = tuple(
        (start, end)
        for start, end in [
            *((mention.start, mention.end) for mention in _semantic_number_mentions(text)),
            *((mention.start, mention.end) for mention in _unit_mentions(text)),
            *_legal_reference_ranges(text),
        ]
    )
    return _meaningful_word_mentions(text, semantic_ranges)


def _replace_block_edits(
    source: Sequence[_LexicalMention], candidate: Sequence[_LexicalMention]
) -> tuple[list[int], list[int]]:
    if len(source) * len(candidate) > 4096:
        return list(range(len(source))), list(range(len(candidate)))
    rows = len(source) + 1
    columns = len(candidate) + 1
    costs = [[0] * columns for _ in range(rows)]
    operations = [[""] * columns for _ in range(rows)]
    for index in range(1, rows):
        costs[index][0] = index
        operations[index][0] = "delete"
    for index in range(1, columns):
        costs[0][index] = index
        operations[0][index] = "insert"
    for source_index in range(1, rows):
        for candidate_index in range(1, columns):
            equivalent = _tokens_equivalent(
                source[source_index - 1].normalized,
                candidate[candidate_index - 1].normalized,
            )
            choices = (
                (costs[source_index - 1][candidate_index - 1] + (0 if equivalent else 2), "match"),
                (costs[source_index - 1][candidate_index] + 1, "delete"),
                (costs[source_index][candidate_index - 1] + 1, "insert"),
            )
            costs[source_index][candidate_index], operations[source_index][candidate_index] = min(
                choices, key=lambda item: (item[0], {"match": 0, "delete": 1, "insert": 2}[item[1]])
            )
    deleted: list[int] = []
    inserted: list[int] = []
    source_index = len(source)
    candidate_index = len(candidate)
    while source_index or candidate_index:
        operation = operations[source_index][candidate_index]
        if operation == "match":
            if not _tokens_equivalent(
                source[source_index - 1].normalized,
                candidate[candidate_index - 1].normalized,
            ):
                deleted.append(source_index - 1)
                inserted.append(candidate_index - 1)
            source_index -= 1
            candidate_index -= 1
        elif operation == "delete":
            deleted.append(source_index - 1)
            source_index -= 1
        else:
            inserted.append(candidate_index - 1)
            candidate_index -= 1
    return sorted(deleted), sorted(inserted)


def _validate_lexical_edits(source: str, candidate: str) -> None:
    source_mentions = _lexical_mentions(source)
    candidate_mentions = _lexical_mentions(candidate)
    source_values = [item.normalized for item in source_mentions]
    candidate_values = [item.normalized for item in candidate_mentions]
    matcher = SequenceMatcher(None, source_values, candidate_values, autojunk=False)
    deleted: list[int] = []
    inserted: list[int] = []
    for tag, source_start, source_end, candidate_start, candidate_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        block_deleted, block_inserted = _replace_block_edits(
            source_mentions[source_start:source_end],
            candidate_mentions[candidate_start:candidate_end],
        )
        deleted.extend(source_start + index for index in block_deleted)
        inserted.extend(candidate_start + index for index in block_inserted)

    correction_ranges = _self_correction_ranges(source)
    filler_ranges = _explicit_filler_ranges(source)
    deleted_set = set(deleted)
    for index in deleted:
        mention = source_mentions[index]
        matching_filler_ranges = [
            (start, end) for start, end in filler_ranges if mention.start < end and start < mention.end
        ]
        if matching_filler_ranges and any(
            {
                other_index
                for other_index, other in enumerate(source_mentions)
                if other.start < end and start < other.end
            }
            <= deleted_set
            for start, end in matching_filler_ranges
        ):
            continue
        if any(mention.start < end and start < mention.end for start, end in correction_ranges):
            continue
        previous_same = (
            index > 0
            and _tokens_equivalent(source_mentions[index - 1].normalized, mention.normalized)
            and index - 1 not in deleted_set
        )
        next_same = (
            index + 1 < len(source_mentions)
            and _tokens_equivalent(source_mentions[index + 1].normalized, mention.normalized)
            and index + 1 not in deleted_set
        )
        correction_rebind = any(
            other_index not in deleted_set
            and _tokens_equivalent(other.normalized, mention.normalized)
            and any(
                min(mention.start, other.end) < end and start < max(mention.end, other.start)
                for start, end in correction_ranges
            )
            for other_index, other in enumerate(source_mentions)
            if other_index != index
        )
        if previous_same or next_same or correction_rebind:
            continue
        raise SafetyError("content_loss")

    # The budget is deliberately constant, not proportional to transcript
    # length.  It permits at most two closed-list grammar repairs and no novel
    # content word, however long the dictation is.
    grammar_insertions = 0
    for index in inserted:
        if candidate_mentions[index].normalized not in _GRAMMAR_INSERTION_WORDS:
            raise SafetyError("content_novelty")
        grammar_insertions += 1
    if grammar_insertions > 2:
        raise SafetyError("content_addition")


def _critical_ranges(text: str) -> tuple[tuple[int, int, str], ...]:
    candidates: list[tuple[int, int, str]] = []
    for pattern in (_AMOUNT, _LEGAL_REFERENCE, _NORM, _CRITICAL_LITERAL, _NUMBER):
        candidates.extend((match.start(), match.end(), match.group(0)) for match in pattern.finditer(text))
    selected: list[tuple[int, int, str]] = []
    for item in sorted(candidates, key=lambda value: (value[0], -(value[1] - value[0]))):
        if any(item[0] < other[1] and other[0] < item[1] for other in selected):
            continue
        selected.append(item)
    return tuple(sorted(selected))


def parse_policy_markers_bytes(raw: bytes) -> tuple[str, ...]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SafetyError("invalid_protection_policy") from error
    return _validate_policy_markers_value(value)


def load_policy_markers(path: Path) -> tuple[str, ...]:
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise SafetyError("invalid_protection_policy") from error
    return parse_policy_markers_bytes(raw)


def _validate_policy_markers_value(value: object) -> tuple[str, ...]:
    if not isinstance(value, dict):
        raise SafetyError("invalid_protection_policy")
    policy_id = value.get("policy_id")
    if policy_id not in {"lfm2_qad_lexical_v1", "gemma_lexical_v1"}:
        raise SafetyError("invalid_protection_policy")
    if policy_id == "lfm2_qad_lexical_v1":
        if (
            value.get("schema_version") != 2
            or set(value) != {"schema_version", "policy_id", "model_binding", "max_spans", "markers"}
            or value.get("model_binding")
            != {
                "base_repository_id": "LiquidAI/LFM2.5-350M-Base",
                "base_revision": "9960764e30892e01f29a6dc23df2533fcd8bd5ae",
                "tokenizer_json_sha256": "4905ab82b2cfc25e0c88adc8f4eeffe759c57c5626312b30b0aaeaf8ad3379bc",
                "vocabulary_size": 65_536,
                "prompt_contract": "plain_completion_v1",
                "catalog_prompt_sha256": "e0ff2d5297f3d4d5ae7b8af85ea1cf52a24704bfb2e61990eab6de52b42058d8",
                "training_prompt_sha256": "372f879803334a68e310fe2e658c11678600baf0f4ef72834e4acd409f747dd6",
                "output_contract": "plain_text_v1",
                "generation_max_new_tokens": 384,
                "runtime_input": "raw_transcript_no_keep_markers",
            }
        ):
            raise SafetyError("invalid_protection_policy")
    elif value.get("schema_version") != 1:
        raise SafetyError("invalid_protection_policy")
    if value.get("max_spans") != 32 or not isinstance(value.get("markers"), list):
        raise SafetyError("invalid_protection_policy")
    markers = tuple(chr(ord("A") + index) if index < 26 else f"A{chr(ord('A') + index - 26)}" for index in range(32))
    expected = tuple(f"⟦KEEP_{label}⟧" for label in markers)
    observed: list[str] = []
    for index, item in enumerate(value["markers"]):
        if (
            not isinstance(item, dict)
            or (policy_id == "lfm2_qad_lexical_v1" and set(item) != {"marker_index", "marker"})
            or item.get("marker_index") != index
            or not isinstance(item.get("marker"), str)
        ):
            raise SafetyError("invalid_protection_policy")
        observed.append(item["marker"])
    if tuple(observed) != expected:
        raise SafetyError("invalid_protection_policy")
    return expected


def protect_transcript(text: str, markers: tuple[str, ...]) -> ProtectedTranscript:
    if "⟦KEEP_" in text:
        raise SafetyError("reserved_marker_collision")
    ranges = _critical_ranges(text)
    if len(ranges) > len(markers):
        raise SafetyError("too_many_protected_spans")
    pieces: list[str] = []
    values: list[str] = []
    position = 0
    for index, (start, end, value) in enumerate(ranges):
        pieces.append(text[position:start])
        pieces.append(markers[index])
        values.append(value)
        position = end
    pieces.append(text[position:])
    return ProtectedTranscript("".join(pieces), markers[: len(values)], tuple(values))


def restore_protected_values(protected: ProtectedTranscript, generated: str) -> str:
    if tuple(match.group(0) for match in _MARKER.finditer(generated)) != protected.markers:
        raise SafetyError("damaged_placeholder")
    restored = generated
    for marker, value in zip(protected.markers, protected.values, strict=True):
        if restored.count(marker) != 1:
            raise SafetyError("damaged_placeholder")
        restored = restored.replace(marker, value)
    if _MARKER.search(restored) or "⟦KEEP_" in restored:
        raise SafetyError("unknown_placeholder")
    return restored


def _inline_text(value: str) -> str:
    output: list[str] = []
    position = 0
    open_tag: str | None = None
    for match in _TAG.finditer(value):
        output.append(value[position : match.start()])
        closing, tag = match.groups()
        if tag == "BR" and not closing and open_tag is None:
            output.append("\n")
        elif tag in _INLINE_TAGS:
            if closing and open_tag == tag:
                open_tag = None
            elif not closing and open_tag is None:
                open_tag = tag
            else:
                raise SafetyError("invalid_sst")
        else:
            raise SafetyError("invalid_sst")
        position = match.end()
    output.append(value[position:])
    if open_tag is not None:
        raise SafetyError("invalid_sst")
    text = "".join(output)
    if not text:
        raise SafetyError("invalid_sst")
    return text


def render_plain_sst(value: str) -> str:
    if not value.startswith("[DOC]\n") or not value.endswith("\n[/DOC]"):
        raise SafetyError("invalid_sst")
    lines = value.split("\n")
    index = 1
    sections: list[str] = []
    block_count = 0
    while index < len(lines) - 1:
        line = lines[index]
        block_count += 1
        if block_count > 128:
            raise SafetyError("invalid_structure")
        if line in {"[OL]", "[UL]"}:
            closing = "[/OL]" if line == "[OL]" else "[/UL]"
            ordered = line == "[OL]"
            index += 1
            items: list[str] = []
            while index < len(lines) - 1 and lines[index] != closing:
                match = re.fullmatch(r"\[LI([123])\](.*)\[/LI\1\]", lines[index])
                if match is None or len(items) >= 256:
                    raise SafetyError("invalid_sst")
                prefix = "1." if ordered else "-"
                items.append(f"{'  ' * (int(match.group(1)) - 1)}{prefix} {_inline_text(match.group(2))}")
                index += 1
            if index >= len(lines) - 1 or lines[index] != closing or not items:
                raise SafetyError("invalid_sst")
            sections.append("\n".join(items))
            index += 1
            continue
        if line == "[SIGNATURE]":
            index += 1
            signature: list[str] = []
            while index < len(lines) - 1 and lines[index] != "[/SIGNATURE]":
                match = re.fullmatch(r"\[LINE\]([^\[]+)\[/LINE\]", lines[index])
                if match is None or len(signature) >= 32:
                    raise SafetyError("invalid_sst")
                signature.append(match.group(1))
                index += 1
            if index >= len(lines) - 1 or lines[index] != "[/SIGNATURE]" or not signature:
                raise SafetyError("invalid_sst")
            sections.append("\n".join(signature))
            index += 1
            continue
        match = re.match(r"^\[([A-Z0-9_]+)\](.*)$", line)
        if match is None or match.group(1) not in _TEXT_TAGS:
            raise SafetyError("invalid_sst")
        tag, first = match.groups()
        closing = f"[/{tag}]"
        content = [first]
        index += 1
        while not content[-1].endswith(closing):
            if index >= len(lines) - 1:
                raise SafetyError("invalid_sst")
            content.append(lines[index])
            index += 1
        content[-1] = content[-1][: -len(closing)]
        sections.append(_inline_text("\n".join(content)))
    if index != len(lines) - 1 or lines[index] != "[/DOC]" or not sections:
        raise SafetyError("invalid_sst")
    return "\n\n".join(sections)


def render_plain_text(value: str) -> str:
    """Validate and normalize an unwrapped plain_text_v1 completion."""

    text = value.strip()
    if not text:
        raise SafetyError("empty_output")
    text = text.replace("\r\n", "\n")
    if "\r" in text or any(character != "\n" and unicodedata.category(character).startswith("C") for character in text):
        raise SafetyError("control_character_leak")
    if "⟦KEEP_" in text or _MARKER.search(text):
        raise SafetyError("marker_leak")
    if _PLAIN_CONTROL_MARKUP.search(text):
        raise SafetyError("control_markup_leak")
    if (
        _PLAIN_WRAPPER_LABEL.search(text)
        or _PLAIN_BRACKET_LABEL.match(text)
        or _PLAIN_BOILERPLATE.match(text)
        or _PLAIN_OUTER_XML.fullmatch(text)
    ):
        raise SafetyError("unsafe_plain_structure")
    if any(text.startswith(opening) and text.endswith(closing) for opening, closing in _PLAIN_OUTER_QUOTES):
        raise SafetyError("unsafe_plain_structure")
    nonempty_lines = [line for line in text.splitlines() if line.strip()]
    if nonempty_lines and all(line.lstrip().startswith(">") for line in nonempty_lines):
        raise SafetyError("unsafe_plain_structure")
    if text[0] in "[{" and text[-1] in "]}":
        try:
            structured = json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(structured, dict | list):
                raise SafetyError("unsafe_plain_structure")
    if "```" in text or "~~~" in text:
        raise SafetyError("unsafe_plain_structure")
    if text.count("\n") > 4096:
        raise SafetyError("unsafe_plain_structure")
    return text


def validate_content(source: str, candidate: str) -> None:
    checks = (
        (_NORM, "changed_norm"),
        (_CRITICAL_LITERAL, "changed_critical_span"),
    )
    for pattern, code in checks:
        if Counter(pattern.findall(source)) != Counter(pattern.findall(candidate)):
            raise SafetyError(code)
    if _legal_reference_anchors(source) != _legal_reference_anchors(candidate):
        raise SafetyError("changed_legal_reference")
    if _list_item_anchors(source) != _list_item_anchors(candidate):
        raise SafetyError("changed_list_structure")
    if Counter(_semantic_number_anchors(source)) != Counter(_semantic_number_anchors(candidate)):
        raise SafetyError("changed_number")
    if _unit_anchors(source) != _unit_anchors(candidate):
        raise SafetyError("changed_unit")
    source_polarity = Counter(_semantic_lemma(match.group(0)) for match in _POLARITY.finditer(source))
    candidate_polarity = Counter(_semantic_lemma(match.group(0)) for match in _POLARITY.finditer(candidate))
    if source_polarity != candidate_polarity:
        raise SafetyError("changed_polarity")
    source_modality = Counter(match.group(0).casefold() for match in _MODALITY.finditer(source))
    candidate_modality = Counter(match.group(0).casefold() for match in _MODALITY.finditer(candidate))
    if source_modality != candidate_modality:
        raise SafetyError("changed_modality")
    source_length = sum(len(mention.normalized) for mention in _lexical_mentions(source))
    candidate_length = sum(len(mention.normalized) for mention in _lexical_mentions(candidate))
    if source_length >= 24 and candidate_length * 100 < source_length * 40:
        raise SafetyError("content_loss")
    if source_length >= 12 and candidate_length > source_length * 3 + 40:
        raise SafetyError("content_addition")


@remember_scans()
def validate_plain_text_content(source: str, candidate: str) -> None:
    """Prove locally bound semantics and a closed set of permitted deletions."""

    lexical_source = _without_self_corrections(source)
    lexical_source = _without_explicit_fillers(lexical_source)
    lexical_source = _without_exact_word_repetitions(lexical_source)
    _validate_bound_spoken_format_commands(lexical_source, candidate)
    lexical_source = _without_bound_contextual_list_connectives(lexical_source, candidate)
    lexical_source = _render_unambiguous_spoken_legal_references(lexical_source)
    lexical_source = _render_unambiguous_spoken_format_commands(lexical_source)
    lexical_source = _render_spelled_initialisms(lexical_source)
    lexical_source = _render_standard_abbreviations(lexical_source)
    lexical_source = _render_spoken_court_roman(lexical_source)
    semantic_candidate = _render_spoken_court_roman(
        _render_standard_abbreviations(_render_spelled_initialisms(candidate))
    )
    semantic_source = lexical_source
    _validate_unbound_semantic_symbols(semantic_source, semantic_candidate)
    validate_content(semantic_source, semantic_candidate)
    # Detect gross invention before more specific semantic-anchor diagnostics.
    # The allowance is a constant two closed-list grammar tokens, never a
    # transcript-length-dependent invention budget.
    if len(_lexical_mentions(semantic_candidate)) > len(_lexical_mentions(semantic_source)) + 2:
        raise SafetyError("content_addition")
    _validate_positioned_semantic_anchors(semantic_source, semantic_candidate)
    if _semantic_anchors(semantic_source) != _semantic_anchors(semantic_candidate):
        raise SafetyError("changed_semantic_anchor")
    if _named_role_anchors(semantic_source) != _named_role_anchors(semantic_candidate):
        raise SafetyError("changed_named_anchor")
    if _local_operator_anchors(semantic_source, _POLARITY) != _local_operator_anchors(semantic_candidate, _POLARITY):
        raise SafetyError("changed_polarity_position")
    if _local_operator_anchors(semantic_source, _MODALITY) != _local_operator_anchors(semantic_candidate, _MODALITY):
        raise SafetyError("changed_modality_position")
    _validate_explicit_sentence_types(semantic_source, semantic_candidate)
    _validate_lexical_edits(semantic_source, semantic_candidate)
