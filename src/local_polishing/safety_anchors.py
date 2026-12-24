"""Small, dependency-free product safety layer for local SST generation."""

from __future__ import annotations

import re
import threading
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from functools import wraps
from typing import Any


class SafetyError(ValueError):
    """Model output cannot be proven safe enough to return."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ProtectedTranscript:
    text: str
    markers: tuple[str, ...]
    values: tuple[str, ...]


_AMOUNT = re.compile(
    r"(?<!\w)(?:(?:EUR|USD|CHF|€|\$|£)\s*[-+]?\d[\d.]*(?:,\d+)?|"
    r"[-+]?\d[\d.]*(?:,\d+)?\s*(?:EUR|USD|CHF|€|\$|£))(?!\w)",
    re.IGNORECASE,
)
_LEGAL_REFERENCE = re.compile(
    r"(?<!\w)(?:§§?\s*\d+[a-zA-Z]*(?:\s+(?:Abs\.\s*\d+|Satz\s*\d+|Nr\.\s*\d+))*"
    r"|(?:Art\.|Artikel)\s*\d+[a-zA-Z]*|ECLI:[A-Z]{2,}:[A-Z0-9]+(?::[A-Z0-9.]+)+)",
)
_NORM = re.compile(r"(?<!\w)(?:(?:DIN(?:\s+EN)?|ISO|IEC|VDE)\s+[A-Z0-9]+(?:[-:/.][A-Z0-9]+)*)(?!\w)", re.IGNORECASE)
_CRITICAL_LITERAL = re.compile(
    r"(?:https?://[^\s,]+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|"
    r"\b(?:DE\d{20}|[A-Z]{2}\d{2}(?:\s?[A-Z0-9]){10,30})\b|"
    r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b)"
)
_NUMBER = re.compile(r"[-+]?\d+(?:[.,:/-]\d+)*")
_POLARITY = re.compile(r"\b(?:nicht|nichts|kein(?:e|en|em|er|es)?|nie|niemals|weder|ohne)\b", re.IGNORECASE)
_MODALITY = re.compile(
    r"\b(?:muss|musst|müsst|müssen|müsste|kann|kannst|könnt|können|könnte|"
    r"darf|darfst|dürft|dürfen|soll|sollst|sollt|sollen|wird|wirst|werdet|werden|würde|würden)\b",
    re.IGNORECASE,
)
_MARKER = re.compile(r"⟦KEEP_(?:[A-Z]|A[A-F])⟧")
_TAG = re.compile(r"\[(/?)([A-Z0-9_]+)\]")
_TEXT_TAGS = frozenset({"SUBJECT", "H1", "H2", "SALUTATION", "DATE_LINE", "P", "QUOTE", "CLOSING", "ATTACHMENTS", "PS"})
_INLINE_TAGS = frozenset({"B", "U", "BU"})
_PLAIN_CONTROL_MARKUP = re.compile(
    r"(?:"
    r"<\|[^>\r\n]{1,128}\|>|<start_of_turn>|<end_of_turn>|"
    r"<s>|</s>|<unk>|\[PAD\]|\[BOS\]|\[EOS\]|\[INST\]|\[/INST\]|<<SYS>>|<</SYS>>|"
    r"\$\{transcript\}|"
    r"<\s*/?\s*(?:assistant|system|user|response|output|html|body|pre|div|p|span|section|article)"
    r"\b[^>\r\n]{0,256}>|"
    r"\[/?(?:DOC|SUBJECT|H1|H2|SALUTATION|DATE_LINE|P|QUOTE|CLOSING|ATTACHMENTS|PS|"
    r"OL|UL|LI[123]|SIGNATURE|LINE|B|U|BU)\]|\[BR/\]"
    r")",
    re.IGNORECASE,
)
_PLAIN_WRAPPER_LABEL = re.compile(
    r"^\s*(?:>\s*)?(?:(?:[-*+]|\d+[.)])\s+)?(?:#{1,6}\s*)?(?:\*\*|__)?"
    r"(?:bereinigte\s+fassung|bereinigter\s+text|ausgabe|antwort|ergebnis|resultat|result|output|"
    r"cleaned\s+(?:transcript|text)|polished\s+(?:transcript|text)|assistant|system|user|transkript)"
    r"(?:\*\*|__)?\s*:",
    re.IGNORECASE | re.MULTILINE,
)
_PLAIN_BRACKET_LABEL = re.compile(
    r"^\s*\[(?:bereinigte\s+fassung|bereinigter\s+text|ausgabe|antwort|ergebnis|resultat|result|output|"
    r"cleaned\s+(?:transcript|text)|polished\s+(?:transcript|text))\]\s+",
    re.IGNORECASE,
)
_PLAIN_BOILERPLATE = re.compile(
    r"^\s*(?:(?:hier|nachfolgend)\s+(?:ist|folgt)\s+"
    r"(?:dein(?:e|er|en|es)?|ihr(?:e|er|en|es)?|der|die|das)\s+"
    r"(?:bereinigte(?:r|n|s)?\s+(?:fassung|text)|ergebnis)|"
    r"here\s+is\s+(?:your|the)\s+(?:cleaned|polished)\s+(?:transcript|text)|"
    r"(?:the|your)\s+(?:cleaned|polished)\s+(?:transcript|text)\s+(?:is|follows)\s*:?)\b",
    re.IGNORECASE,
)
_PLAIN_OUTER_XML = re.compile(
    r"^\s*<([A-Z][A-Z0-9_.:-]{0,63})(?:\s+[^>\r\n]{1,256})?>[\s\S]*</\1>\s*$",
    re.IGNORECASE,
)
_PLAIN_OUTER_QUOTES = (
    ('"', '"'),
    ("'", "'"),
    ("`", "`"),
    ("**", "**"),
    ("__", "__"),
    ("*", "*"),
    ("_", "_"),
    ("~~", "~~"),
    ("„", "“"),
    ("“", "”"),
    ("‚", "‘"),
    ("«", "»"),
    ("‹", "›"),
)
_WORD = re.compile(r"\w+", re.UNICODE)
_NUMERIC_OR_WORD = re.compile(r"[-+]?\d+(?:[.,:/-]\d+)*|[^\W\d_]+", re.UNICODE)
_GERMAN_CARDINALS = {
    "null": 0,
    "ein": 1,
    "eins": 1,
    "eine": 1,
    "einen": 1,
    "einem": 1,
    "einer": 1,
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "fünf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
    "zehn": 10,
    "elf": 11,
    "zwölf": 12,
    "dreizehn": 13,
    "vierzehn": 14,
    "fünfzehn": 15,
    "sechzehn": 16,
    "siebzehn": 17,
    "achtzehn": 18,
    "neunzehn": 19,
    "zwanzig": 20,
    "dreissig": 30,
    "vierzig": 40,
    "fünfzig": 50,
    "sechzig": 60,
    "siebzig": 70,
    "achtzig": 80,
    "neunzig": 90,
    "hundert": 100,
    "tausend": 1000,
    "million": 1_000_000,
    "millionen": 1_000_000,
}
_GERMAN_ORDINALS = {
    form: value
    for value, forms in {
        1: ("erste", "erster", "ersten", "erstem", "erstes"),
        2: ("zweite", "zweiter", "zweiten", "zweitem", "zweites"),
        3: ("dritte", "dritter", "dritten", "drittem", "drittes"),
        4: ("vierte", "vierter", "vierten", "viertem", "viertes"),
        5: ("fünfte", "fünfter", "fünften", "fünftem", "fünftes"),
        6: ("sechste", "sechster", "sechsten", "sechstem", "sechstes"),
        7: ("siebte", "siebter", "siebten", "siebtem", "siebtes"),
        8: ("achte", "achter", "achten", "achtem", "achtes"),
        9: ("neunte", "neunter", "neunten", "neuntem", "neuntes"),
        10: ("zehnte", "zehnter", "zehnten", "zehntem", "zehntes"),
        11: ("elfte", "elfter", "elften", "elftem", "elftes"),
        12: ("zwölfte", "zwölfter", "zwölften", "zwölftem", "zwölftes"),
        13: ("dreizehnte", "dreizehnter", "dreizehnten"),
        14: ("vierzehnte", "vierzehnter", "vierzehnten"),
        15: ("fünfzehnte", "fünfzehnter", "fünfzehnten"),
        16: ("sechzehnte", "sechzehnter", "sechzehnten"),
        17: ("siebzehnte", "siebzehnter", "siebzehnten"),
        18: ("achtzehnte", "achtzehnter", "achtzehnten"),
        19: ("neunzehnte", "neunzehnter", "neunzehnten"),
        20: ("zwanzigste", "zwanzigster", "zwanzigsten"),
    }.items()
    for form in forms
}
_GERMAN_MONTHS = {
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "maerz": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "dezember": 12,
}
_YEAR_CONTEXT_WORDS = frozenset({"jahr", "jahre", "jahren", "jahreszahl", "kalenderjahr"})
_YEAR_CONTEXT_CONNECTORS = frozenset({"ist", "war", "wird", "bleibt", "lautet"})
# One ordered alternation is intentional.  The regular-expression engine picks
# the first alternative at one position, so a compound such as kWh/m²a or €/m²
# can never also contribute the overlapping kWh, m², €, or m anchors.  This is
# materially different from applying a list of independent findall calls.
_UNIT = re.compile(
    r"(?P<mbit_s>(?<!\w)(?:mbit\s*/\s*s|megabit\s+pro\s+sekunde)(?!\w))|"
    r"(?P<l_min>(?<!\w)(?:l\s*/\s*min|liter\s+pro\s+minute)(?!\w))|"
    r"(?P<l_m2>(?<!\w)(?:l\s*/\s*m(?:²|\^2)|liter\s+pro\s+quadratmeter)(?!\w))|"
    r"(?P<kwh_m2a>(?<!\w)(?:kwh\s*/\s*(?:m(?:²|\^2)\s*a|\(\s*m(?:²|\^2)\s*[·*]\s*a\s*\))|"
    r"kilowattstunden?\s+pro\s+quadratmeter\s+und\s+jahr)(?!\w))|"
    r"(?P<eur_m2>(?<!\w)(?:€\s*/\s*m(?:²|\^2)|(?:euro|eur)\s+pro\s+quadratmeter)(?!\w))|"
    r"(?P<km_h>(?<!\w)(?:km\s*/\s*h|kilometer\s+pro\s+stunde)(?!\w))|"
    r"(?P<kwp>(?<!\w)(?:kwp|kilowatt\s+peak)(?!\w))|"
    r"(?P<mwh>(?<!\w)(?:mwh|megawattstunden?)(?!\w))|"
    r"(?P<nm>(?<!\w)(?:nm|newtonmeter)(?!\w))|"
    r"(?P<mb>(?<!\w)(?:mb|megabyte)(?!\w))|"
    r"(?P<gb>(?<!\w)(?:gb|gigabyte)(?!\w))|"
    r"(?P<kw>(?<!\w)(?:kw|kilowatt)(?!\w))|"
    r"(?P<km>(?<!\w)(?:km|kilometer)(?!\w))|"
    r"(?P<mm>(?<!\w)(?:mm|millimeter)(?!\w))|"
    r"(?P<tonne>(?<!\w)(?:t|tonnen?)(?!\w))|"
    r"(?P<liter>(?<!\w)(?:l|liter)(?!\w))|"
    r"(?P<m2>(?<!\w)(?:m(?:²|\^2)|quadratmeter)(?!\w))|"
    r"(?P<m3>(?<!\w)(?:m(?:³|\^3)|kubikmeter)(?!\w))|"
    r"(?P<kwh>(?<!\w)(?:kwh|kilowattstunden?)(?!\w))|"
    r"(?P<celsius>(?<!\w)(?:°\s*c|grad\s+celsius)(?!\w))|"
    r"(?P<percent>(?<!\w)(?:%|prozent)(?!\w))|"
    r"(?P<eur>(?<!\w)(?:€|eur|euro)(?!\w))|"
    r"(?P<kg>(?<!\w)(?:kg|kilogramm)(?!\w))|"
    r"(?P<cm>(?<!\w)(?:cm|zentimeter)(?!\w))|"
    r"(?P<m>(?<!\w)(?:m|meter)(?!\w))|"
    r"(?P<time>(?<!\w)uhr(?!\w))",
    re.IGNORECASE,
)
_ECLI_REFERENCE = re.compile(r"(?<!\w)ECLI:[A-Z]{2,}:[A-Z0-9]+(?::[A-Z0-9.]+)+")
_LEGAL_REFERENCE_PREFIX = re.compile(r"(?<!\w)(?P<kind>§§?|Art\.|Artikel)(?!\w)", re.IGNORECASE)
_LEGAL_REFERENCE_PART = re.compile(
    r"[\s,;]*(?P<label>Abs\.|Absatz|S\.|Satz|Nr\.|Nummer|lit\.|Buchstabe)\s*",
    re.IGNORECASE,
)
_UNIT_CANONICAL = {
    "mbit_s": "mbit/s",
    "l_min": "l/min",
    "l_m2": "l/m2",
    "kwh_m2a": "kwh/m2a",
    "eur_m2": "eur/m2",
    "km_h": "km/h",
    "kwp": "kwp",
    "mwh": "mwh",
    "nm": "nm",
    "mb": "mb",
    "gb": "gb",
    "kw": "kw",
    "km": "km",
    "mm": "mm",
    "tonne": "t",
    "liter": "l",
    "m2": "m2",
    "m3": "m3",
    "kwh": "kwh",
    "celsius": "celsius",
    "percent": "percent",
    "eur": "eur",
    "kg": "kg",
    "cm": "cm",
    "m": "m",
    "time": "time",
}
_UNIT_WORDS = frozenset(
    {
        "prozent",
        "eur",
        "euro",
        "quadratmeter",
        "kubikmeter",
        "kilometer",
        "stunde",
        "kilowattstunde",
        "kilowattstunden",
        "kilowatt",
        "megawattstunde",
        "megawattstunden",
        "megabit",
        "sekunde",
        "newtonmeter",
        "megabyte",
        "gigabyte",
        "liter",
        "minute",
        "peak",
        "millimeter",
        "tonne",
        "tonnen",
        "jahr",
        "grad",
        "celsius",
        "kilogramm",
        "zentimeter",
        "meter",
        "uhr",
    }
)
_ACOUSTIC_FILLER_WORDS = frozenset({"äh", "ähm", "hm", "uh"})
_PAUSED_FILLER_SEQUENCES = (
    ("also",),
    ("gewissermassen",),
    ("halt",),
    ("im", "grunde"),
    ("irgendwie",),
    ("genau",),
    ("na", "ja"),
    ("praktisch",),
    ("quasi",),
    ("sozusagen",),
    ("um",),
    ("you", "know"),
    ("i", "mean"),
)
_FILLER_WORDS = frozenset(_ACOUSTIC_FILLER_WORDS | {word for sequence in _PAUSED_FILLER_SEQUENCES for word in sequence})
_GRAMMAR_INSERTION_WORDS = frozenset(
    {
        "der",
        "die",
        "das",
        "den",
        "dem",
        "des",
        "ein",
        "eine",
        "einen",
        "einem",
        "einer",
        "eines",
        "zu",
        "zur",
        "zum",
    }
)
_ROLE_CONTEXT_EXEMPT = frozenset(
    {
        "und",
        "oder",
        "aber",
        "der",
        "die",
        "das",
        "den",
        "dem",
        "des",
        "ein",
        "eine",
        "einen",
        "einem",
        "einer",
        "eines",
        "zu",
        "zur",
        "zum",
        "im",
        "in",
        "am",
        "an",
        "auf",
        "von",
        "für",
        "mit",
        "wir",
        "ich",
        "sie",
        "er",
        "es",
        *_FILLER_WORDS,
    }
)
_NAME_ROLES = frozenset({"herr", "frau", "dr", "doktor", "prof", "professor", "firma", "unternehmen"})
_SPOKEN_NAME_ROLES = frozenset({"herr", "frau", "dr", "doktor", "prof", "professor"})
_CLAUSE_BREAK = re.compile(r"[.!?;:\n]")
_SEMANTIC_FORMS = {
    form: lemma
    for lemma, forms in {
        "ablehnen": ("ablehnen", "abgelehnt", "lehne", "lehnt", "lehnte", "lehnten"),
        "akzeptieren": ("akzeptieren", "akzeptiert", "akzeptiere", "akzeptierte", "akzeptierten"),
        "genehmigen": ("genehmigen", "genehmigt", "genehmige", "genehmigte", "genehmigten"),
        "bewilligen": ("bewilligen", "bewilligt", "bewilligte", "bewilligten"),
        "kündigen": ("kündigen", "gekündigt", "kündigt", "kündigte", "kündigten"),
        "verlängern": ("verlängern", "verlängert", "verlängerte", "verlängerten"),
        "widerrufen": ("widerrufen", "widerruft", "widerrief", "widerriefen"),
        "bestätigen": ("bestätigen", "bestätigt", "bestätigte", "bestätigten"),
        "erlauben": ("erlauben", "erlaubt", "erlaubte", "erlaubten"),
        "verbieten": ("verbieten", "verboten", "verbietet", "verbot", "verboten"),
        "erhöhen": ("erhöhen", "erhöht", "erhöhte", "erhöhten"),
        "senken": ("senken", "gesenkt", "senkt", "senkte", "senkten"),
        "zahlen": ("zahlen", "bezahlen", "gezahlt", "bezahlt", "zahlt", "zahlte", "zahlten"),
        "schulden": ("schulden", "schuldet", "schuldete", "schuldeten"),
        "kaufen": ("kaufen", "gekauft", "kauft", "kaufte", "kauften"),
        "verkaufen": ("verkaufen", "verkauft", "verkaufte", "verkauften"),
        "mieten": ("mieten", "gemietet", "mietet", "mietete", "mieteten"),
        "vermieten": ("vermieten", "vermietet", "vermietete", "vermieteten"),
        "senden": ("senden", "gesendet", "sendet", "sandte", "sandten"),
        "erhalten": ("erhalten", "erhält", "erhielt", "erhielten"),
        "beginnen": ("beginnen", "begonnen", "beginnt", "begann", "begannen"),
        "enden": ("enden", "beendet", "endet", "endete", "endeten"),
        "kein": ("kein", "keine", "keinen", "keinem", "keiner", "keines"),
    }.items()
    for form in forms
}
_REVIEWED_LEXICAL_EQUIVALENTS = frozenset(
    {
        frozenset({"mietvertag", "mietvertrag"}),
    }
)
_FORMAT_COMMAND_NOUN_GUARDS = frozenset(
    {
        "der",
        "die",
        "das",
        "den",
        "dem",
        "des",
        "ein",
        "eine",
        "einen",
        "einem",
        "einer",
        "eines",
        "kein",
        "keine",
        "keinen",
        "keinem",
        "keiner",
        "keines",
        "mit",
        "ohne",
        "als",
        "wort",
        "begriff",
        "zeichen",
    }
)
_FORMAT_COMMAND_COPULAS = frozenset({"ist", "sind", "war", "waren", "bleibt", "heisst", "bedeutet"})
_FORMAT_COMMAND_LINE_GUARDS = _FORMAT_COMMAND_NOUN_GUARDS | frozenset(
    {"nach", "laut", "gemaess", "in", "im", "zu", "zum"}
)
_SPOKEN_LINE_BREAK_COMMAND = re.compile(
    r"\s+(?P<command>neue\s+zeile|zeilenumbruch|neuer\s+absatz|absatz)\s+",
    re.IGNORECASE,
)
_SPOKEN_INLINE_FORMAT_COMMAND = re.compile(r"\s+(?P<command>komma)(?=\s+[^\W\d_]+)", re.IGNORECASE)
_SPOKEN_TERMINAL_FORMAT_COMMAND = re.compile(
    r"\s+(?P<command>punkt|fragezeichen|ausrufezeichen)\s*$",
    re.IGNORECASE,
)
_SPOKEN_LEGAL_REFERENCE_PREFIX = re.compile(
    r"(?<!\w)(?P<kind>paragraph|paragraf|artikel)\b",
    re.IGNORECASE,
)
_SPOKEN_LIST_ITEM = re.compile(
    r"(?<!\w)(?P<item>erstens|zweitens|drittens|viertens|fünftens|sechstens|siebtens|achtens|neuntens|zehntens)(?!\w)",
    re.IGNORECASE,
)
_SPOKEN_LIST_ITEM_VALUES = {
    "erstens": 1,
    "zweitens": 2,
    "drittens": 3,
    "viertens": 4,
    "fünftens": 5,
    "sechstens": 6,
    "siebtens": 7,
    "achtens": 8,
    "neuntens": 9,
    "zehntens": 10,
}
_DIGIT_LIST_ITEM = re.compile(r"(?m)^\s*(?P<item>[0-9]{1,3})[.)](?=\s)")
_SPELLED_INITIALISM = re.compile(r"(?<!\w)(?P<letters>[A-ZÄÖÜ](?:\s+[A-ZÄÖÜ]){1,})(?!\w)")
_STANDARD_UST_ID = re.compile(r"(?<!\w)(?:ustid|ust\s*-\s*idnr\.?)(?!\w)", re.IGNORECASE)
_SPOKEN_COURT_ROMAN = re.compile(r"(?P<prefix>[–—-]\s*)(?P<number>[A-Za-zÄÖÜäöüß]+)\s+(?P<division>ZR|R)(?!\w)")


class _CheckMemory(threading.local):
    results: dict[tuple[Callable[[str], Any], str], Any] | None = None


_check_memory = _CheckMemory()


@contextmanager
def remember_scans() -> Iterator[None]:
    """Let one comparison scan each text once.

    The scans below are pure, and a comparison needs the same few texts many
    times. Results live until the outermost block ends, so no dictated text
    stays in memory after its check.
    """

    if _check_memory.results is not None:
        yield
        return
    _check_memory.results = {}
    try:
        yield
    finally:
        _check_memory.results = None


def _scanned_once[T](scan: Callable[[str], T]) -> Callable[[str], T]:
    """Remember an immutable result inside ``remember_scans``."""

    @wraps(scan)
    def remembered(text: str) -> T:
        results = _check_memory.results
        if results is None:
            return scan(text)
        key = (scan, text)
        if key not in results:
            results[key] = scan(text)
        return results[key]

    return remembered


class _Spans:
    """Overlap test against non-empty half-open ranges in logarithmic time."""

    __slots__ = ("_ends", "_starts")

    def __init__(self, ranges: Iterable[tuple[int, int]]) -> None:
        self._starts: list[int] = []
        self._ends: list[int] = []
        for start, end in sorted(ranges):
            if self._ends and start <= self._ends[-1]:
                self._ends[-1] = max(self._ends[-1], end)
            else:
                self._starts.append(start)
                self._ends.append(end)

    def overlap(self, start: int, end: int) -> bool:
        index = bisect_right(self._ends, start)
        return index < len(self._starts) and self._starts[index] < end


def _german_number_value(word: str) -> int | None:
    normalized = word.casefold()
    direct = _GERMAN_CARDINALS.get(normalized)
    if direct is not None:
        return direct
    ordinal = _GERMAN_ORDINALS.get(normalized)
    if ordinal is not None:
        return ordinal
    for scale, multiplier in (("millionen", 1_000_000), ("million", 1_000_000), ("tausend", 1000), ("hundert", 100)):
        if scale not in normalized:
            continue
        prefix, suffix = normalized.split(scale, 1)
        prefix_value = 1 if not prefix else _german_number_value(prefix)
        suffix_value = 0 if not suffix else _german_number_value(suffix)
        if prefix_value is not None and suffix_value is not None:
            return prefix_value * multiplier + suffix_value
    if "und" in normalized:
        unit, tens = normalized.split("und", 1)
        unit_value = _german_number_value(unit)
        tens_value = _german_number_value(tens)
        if unit_value is not None and 0 < unit_value < 10 and tens_value is not None and tens_value % 10 == 0:
            return unit_value + tens_value
    return None


def _german_ordinal_value(word: str) -> int | None:
    normalized = word.casefold()
    direct = _GERMAN_ORDINALS.get(normalized)
    if direct is not None:
        return direct
    for suffix in ("sten", "ster", "stem", "stes", "ste"):
        if not normalized.endswith(suffix):
            continue
        value = _german_number_value(normalized[: -len(suffix)])
        if value is not None and 21 <= value <= 31:
            return value
    return None


def _digit_values(value: str) -> tuple[str, ...]:
    normalized = value.lstrip("+")
    sign = "-" if normalized.startswith("-") else ""
    normalized = normalized.lstrip("-")
    for grouping_separator, decimal_separator in ((".", ","), (",", ".")):
        grouped_decimal = re.fullmatch(
            rf"(?P<whole>\d{{1,3}}(?:{re.escape(grouping_separator)}\d{{3}})+)"
            rf"{re.escape(decimal_separator)}(?P<fraction>\d+)",
            normalized,
        )
        if grouped_decimal is not None:
            whole = grouped_decimal.group("whole").replace(grouping_separator, "")
            fraction = grouped_decimal.group("fraction").rstrip("0") or "0"
            return (f"{sign}{int(whole)}.{fraction}",)
    if re.search(r"[:/-]", normalized) and re.search(r"[.,]", normalized):
        # "1,5-2" and "8.30-12" are ranges of numbers with their own separators.
        values: list[str] = []
        for index, part in enumerate(re.split(r"[:/-]", normalized)):
            values.extend(_digit_values(f"{sign if index == 0 else ''}{part}"))
        return tuple(values)
    if "." in normalized and "," in normalized:
        raise SafetyError("changed_number")
    if "," in normalized and all(separator not in normalized for separator in ".:/-"):
        grouped_integer = re.fullmatch(r"\d{1,3}(?:,\d{3})+", normalized)
        if grouped_integer is not None and normalized.count(",") > 1:
            return (f"{sign}{int(normalized.replace(',', ''))}",)
        decimal_comma = re.fullmatch(r"(?P<whole>\d+),(?P<fraction>\d+)", normalized)
        if decimal_comma is None:
            raise SafetyError("changed_number")
        whole = decimal_comma.group("whole")
        fraction = decimal_comma.group("fraction")
        return (f"{sign}{int(whole)}.{fraction.rstrip('0') or '0'}",)
    if "." in normalized:
        parts = normalized.split(".")
        if len(parts) >= 2 and all(len(part) == 3 for part in parts[1:]):
            return (f"{sign}{int(''.join(parts))}",)
        if len(parts) > 2 and re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", normalized) is None:
            raise SafetyError("changed_number")
        return tuple(f"{sign if index == 0 else ''}{int(part)}" for index, part in enumerate(parts))
    if any(separator in normalized for separator in ":/-"):
        parts = re.split(r"[:/-]", normalized)
        return tuple(f"{sign if index == 0 else ''}{int(part)}" for index, part in enumerate(parts))
    return (f"{sign}{int(normalized)}",)


@dataclass(frozen=True, slots=True)
class _NumberMention:
    start: int
    end: int
    values: tuple[str, ...]
    kind: str = "number"
    repairable_source: bool = True


@dataclass(frozen=True, slots=True)
class _FormatCommandAnchor:
    kind: str
    left: str
    right: str
    mark: str
    left_occurrence: int
    right_occurrence: int


@dataclass(frozen=True, slots=True)
class _UnitMention:
    start: int
    end: int
    unit: str


@dataclass(frozen=True, slots=True)
class _BoundSemanticAnchor:
    start: int
    end: int
    values: tuple[str, ...]
    unit: str | None
    left_context: tuple[str, ...]
    right_context: tuple[str, ...]
    kind: str
    mentions: tuple[_NumberMention, ...]


@dataclass(frozen=True, slots=True)
class _LexicalMention:
    text: str
    normalized: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _LegalReferenceMention:
    start: int
    end: int
    anchor: tuple[str, ...]


def _list_item_anchors(text: str) -> tuple[int, ...]:
    mentions = [
        (match.start(), _SPOKEN_LIST_ITEM_VALUES[match.group("item").casefold()])
        for match in _SPOKEN_LIST_ITEM.finditer(text)
    ]
    mentions.extend((match.start("item"), int(match.group("item"))) for match in _DIGIT_LIST_ITEM.finditer(text))
    return tuple(value for _start, value in sorted(mentions))


def _digit_list_item_ranges(text: str) -> tuple[tuple[int, int], ...]:
    return tuple(match.span("item") for match in _DIGIT_LIST_ITEM.finditer(text))


def _next_legal_number(text: str, start: int) -> tuple[tuple[str, ...], int] | None:
    tail = text[start:]
    mentions = _semantic_number_mentions(tail)
    if not mentions:
        return None
    mention = mentions[0]
    if tail[: mention.start].strip() or mention.kind != "number" or len(mention.values) != 1:
        return None
    end = start + mention.end
    suffix = text[end : end + 1]
    value = mention.values[0]
    if suffix and suffix.isalpha() and not suffix.isspace():
        value = f"{value}{suffix.casefold()}"
        end += 1
    else:
        separated_suffix = re.match(
            r"\s+(?P<suffix>[a-z])(?=(?:[\s,;]+(?:Abs\.|Absatz|S\.|Satz|Nr\.|Nummer)(?!\w)|\s+[A-ZÄÖÜ]))",
            text[end:],
            re.IGNORECASE,
        )
        if separated_suffix is not None:
            value = f"{value}{separated_suffix.group('suffix').casefold()}"
            end += separated_suffix.end()
    return (value,), end


@_scanned_once
def _legal_reference_mentions(text: str) -> tuple[_LegalReferenceMention, ...]:
    result: list[_LegalReferenceMention] = [
        _LegalReferenceMention(match.start(), match.end(), ("ecli", match.group(0).casefold()))
        for match in _ECLI_REFERENCE.finditer(text)
    ]
    labels = {
        "abs.": "abs",
        "absatz": "abs",
        "s.": "sentence",
        "satz": "sentence",
        "nr.": "number",
        "nummer": "number",
        "lit.": "letter",
        "buchstabe": "letter",
    }
    for prefix in _LEGAL_REFERENCE_PREFIX.finditer(text):
        first = _next_legal_number(text, prefix.end())
        if first is None:
            continue
        values, end = first
        kind = "section" if prefix.group("kind").startswith("§") else "article"
        anchor = [kind, values[0]]
        while True:
            part = _LEGAL_REFERENCE_PART.match(text, end)
            if part is None:
                break
            label = labels[part.group("label").casefold()]
            if label == "letter":
                following_letter = re.match(r"(?P<letter>[a-z])(?!\w)", text[part.end() :], re.IGNORECASE)
                if following_letter is None:
                    break
                end = part.end() + following_letter.end()
                anchor.extend((label, following_letter.group("letter").casefold()))
                continue
            following = _next_legal_number(text, part.end())
            if following is None:
                break
            values, end = following
            anchor.extend((label, values[0]))
        result.append(_LegalReferenceMention(prefix.start(), end, tuple(anchor)))
    return tuple(sorted(result, key=lambda item: item.start))


def _legal_reference_anchors(text: str) -> tuple[tuple[str, ...], ...]:
    return tuple(mention.anchor for mention in _legal_reference_mentions(text))


def _legal_reference_ranges(text: str) -> tuple[tuple[int, int], ...]:
    return tuple((mention.start, mention.end) for mention in _legal_reference_mentions(text))


def _compose_german_number_run(values: list[int]) -> int:
    total = 0
    current = 0
    for value in values:
        if value >= 1_000_000:
            total += max(1, current) * value
            current = 0
        elif value == 1_000:
            total += max(1, current) * 1_000
            current = 0
        elif value == 100:
            current = max(1, current) * 100
        else:
            current += value
    return total + current


def _integer_components(values: tuple[str, ...]) -> tuple[int, ...] | None:
    if not all(re.fullmatch(r"-?[0-9]+", value) for value in values):
        return None
    return tuple(int(value) for value in values)


def _valid_date_values(values: tuple[str, ...]) -> bool:
    components = _integer_components(values)
    if components is None or len(components) != 3:
        return False
    day, month, year = components
    if year < 1000 or year > 9999:
        return False
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def _valid_time_values(values: tuple[str, ...]) -> bool:
    components = _integer_components(values)
    if components is None or not 1 <= len(components) <= 3:
        return False
    hour, *remainder = components
    return 0 <= hour <= 23 and all(0 <= component <= 59 for component in remainder)


def _digit_kind(token: str, values: tuple[str, ...]) -> str:
    date_match = re.fullmatch(r"[0-9]{1,2}([./-])[0-9]{1,2}\1[0-9]{4}", token)
    if date_match is not None:
        return "date" if _valid_date_values(values) else "invalid"
    time_match = re.fullmatch(r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?", token)
    if time_match is not None:
        return "time" if _valid_time_values(values) else "invalid"
    return "number"


def _has_explicit_year_context(
    text: str,
    matches: list[re.Match[str]],
    index: int,
    end_index: int,
) -> bool:
    """Return whether a split 19/20 + suffix sequence is clearly a year."""

    current_start = matches[index].start()
    current_end = matches[end_index].end()
    following_unit = _UNIT.search(text, current_end)
    if following_unit is not None:
        gap = text[current_end : following_unit.start()]
        if _CLAUSE_BREAK.search(gap) is None and _WORD.search(gap) is None:
            return False
    for previous_index in range(max(0, index - 3), index):
        previous = matches[previous_index]
        if _CLAUSE_BREAK.search(text[previous.end() : current_start]) is not None:
            continue
        word = previous.group(0).casefold()
        if word in _YEAR_CONTEXT_WORDS:
            intervening = (match.group(0).casefold() for match in matches[previous_index + 1 : index])
            if all(token in _YEAR_CONTEXT_CONNECTORS for token in intervening):
                return True
        if previous_index == index - 1 and word in _GERMAN_MONTHS:
            return True
    return False


@_scanned_once
def _semantic_number_mentions(text: str) -> tuple[_NumberMention, ...]:
    matches = list(_NUMERIC_OR_WORD.finditer(text))
    tokens = [match.group(0) for match in matches]
    list_item_ranges = _digit_list_item_ranges(text)
    mentions: list[_NumberMention] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _NUMBER.fullmatch(token):
            if any(matches[index].start() < end and start < matches[index].end() for start, end in list_item_ranges):
                index += 1
                continue
            values = _digit_values(token)
            kind = _digit_kind(token, values)
            if kind == "time":
                values = tuple(values[index] for index in range(len(values)))
                while len(values) > 1 and values[-1] == "0":
                    values = values[:-1]
            mentions.append(
                _NumberMention(
                    matches[index].start(),
                    matches[index].end(),
                    values,
                    kind=kind,
                )
            )
            index += 1
            continue
        ordinal = _german_ordinal_value(token)
        if ordinal is not None and index + 2 < len(tokens):
            month_word = tokens[index + 1].casefold()
            month = _german_ordinal_value(month_word) or _GERMAN_MONTHS.get(month_word)
            year_first = _german_number_value(tokens[index + 2])
            if month is not None and year_first is not None:
                consumed = 3
                year = year_first
                if index + 3 < len(tokens):
                    year_second = _german_number_value(tokens[index + 3])
                    if year_first in {19, 20} and year_second is not None and year_second < 100:
                        year = year_first * 100 + year_second
                        consumed = 4
                mentions.append(
                    _NumberMention(
                        matches[index].start(),
                        matches[index + consumed - 1].end(),
                        (str(ordinal), str(month), str(year)),
                        kind=("date" if _valid_date_values((str(ordinal), str(month), str(year))) else "invalid"),
                    )
                )
                index += consumed
                continue
        value = _german_number_value(token)
        if value is None:
            index += 1
            continue
        if token.casefold() == "acht":
            clause_start = max(
                (item.end() for item in _CLAUSE_BREAK.finditer(text, 0, matches[index].start())),
                default=0,
            )
            clause_end_match = _CLAUSE_BREAK.search(text, matches[index].end())
            clause_end = clause_end_match.start() if clause_end_match is not None else len(text)
            clause_word_matches = list(_WORD.finditer(text, clause_start, clause_end))
            clause_words = [_normalize_word(item.group(0)) for item in clause_word_matches]
            acht_index = next(
                (
                    word_index
                    for word_index, item in enumerate(clause_word_matches)
                    if item.start() == matches[index].start()
                ),
                -1,
            )
            give_forms = frozenset({"geben", "gebe", "gib", "gibt", "gebt", "gab", "gaben", "gegeben"})
            before = clause_words[max(0, acht_index - 3) : acht_index]
            after = clause_words[acht_index + 1 : acht_index + 4]
            idiom_continuations = frozenset({"auf", "darauf", "dass", "damit", "wenn", "ob", "und", "oder"})
            if acht_index >= 0 and (
                (any(word in give_forms for word in before) and (not after or after[0] in idiom_continuations))
                or (after and after[0] in give_forms)
                or (any(word in {"ausser", "außer"} for word in before) and "lassen" in after)
                or (before and before[-1] == "in" and "nehmen" in after)
            ):
                index += 1
                continue
        if token.casefold() in {"ein", "eine", "einen", "einem", "einer"}:
            following = tokens[index + 1].casefold() if index + 1 < len(tokens) else ""
            if following not in _UNIT_WORDS and following not in {"hundert", "tausend", "million", "millionen"}:
                index += 1
                continue
        if index + 2 < len(tokens) and tokens[index + 1].casefold() == "komma":
            fraction = _german_number_value(tokens[index + 2])
            separators = (
                text[matches[index].end() : matches[index + 1].start()],
                text[matches[index + 1].end() : matches[index + 2].start()],
            )
            if (
                fraction is not None
                and fraction < 100
                and all(re.fullmatch(r"[\s-]*", separator) is not None for separator in separators)
            ):
                fraction_digits = [str(fraction)]
                cursor = index + 3
                while cursor < len(tokens):
                    separator = text[matches[cursor - 1].end() : matches[cursor].start()]
                    following_fraction = _german_number_value(tokens[cursor])
                    if (
                        re.fullmatch(r"[\s-]*", separator) is None
                        or following_fraction is None
                        or not 0 <= following_fraction <= 9
                    ):
                        break
                    fraction_digits.append(str(following_fraction))
                    cursor += 1
                normalized_fraction = "".join(fraction_digits).rstrip("0") or "0"
                mentions.append(
                    _NumberMention(
                        matches[index].start(),
                        matches[cursor - 1].end(),
                        (f"{value}.{normalized_fraction}",),
                    )
                )
                index = cursor
                continue
        run = [value]
        cursor = index + 1
        while cursor < len(tokens):
            separator = text[matches[cursor - 1].end() : matches[cursor].start()]
            if re.fullmatch(r"[\s-]*", separator) is None:
                break
            if tokens[cursor].casefold() in {"ein", "eine", "einen", "einem", "einer"}:
                break
            following = _german_number_value(tokens[cursor])
            if following is None or tokens[cursor].casefold() in _GERMAN_ORDINALS:
                break
            run.append(following)
            cursor += 1
        split_year = len(run) == 2 and run[0] in {19, 20} and run[1] < 100
        explicit_year = split_year and _has_explicit_year_context(text, matches, index, cursor - 1)
        number = run[0] * 100 + run[1] if explicit_year else _compose_german_number_run(run)
        mentions.append(
            _NumberMention(
                matches[index].start(),
                matches[cursor - 1].end(),
                (str(number),),
                repairable_source=(len(run) == 1 or explicit_year or any(component >= 100 for component in run)),
            )
        )
        index = cursor
    merged: list[_NumberMention] = []
    for mention in mentions:
        if merged:
            previous = merged[-1]
            separator = text[previous.end : mention.start]
            if (
                previous.kind == "number"
                and mention.kind == "number"
                and re.fullmatch(r"\s+schrägstrich\s+", separator, re.IGNORECASE) is not None
            ):
                merged[-1] = _NumberMention(
                    previous.start,
                    mention.end,
                    previous.values + mention.values,
                    kind="number",
                    repairable_source=previous.repairable_source and mention.repairable_source,
                )
                continue
        merged.append(mention)
    return tuple(merged)


def _render_unambiguous_spoken_legal_references(text: str) -> str:
    replacements: list[tuple[int, int, str]] = []
    for match in _SPOKEN_LEGAL_REFERENCE_PREFIX.finditer(text):
        clause_end_match = _CLAUSE_BREAK.search(text, match.end())
        clause_end = clause_end_match.start() if clause_end_match is not None else len(text)
        tail = text[match.end() : clause_end]
        mentions = _semantic_number_mentions(tail)
        if not mentions:
            continue
        number = mentions[0]
        if tail[: number.start].strip(" \t\r\n,;:—–-") or len(number.values) != 1:
            continue
        prefix = "Art." if _normalize_word(match.group("kind")) == "artikel" else "§"
        replacements.append(
            (
                match.start(),
                match.end() + number.end,
                f"{prefix} {number.values[0]}",
            )
        )
    rendered = text
    for start, end, replacement in reversed(replacements):
        rendered = f"{rendered[:start]}{replacement}{rendered[end:]}"
    return rendered


def _semantic_number_anchors(text: str) -> tuple[str, ...]:
    return tuple(value for mention in _semantic_number_mentions(text) for value in mention.values)


def _literal_zero_signature(raw: str, kind: str) -> tuple[str, ...]:
    signless = raw.lstrip("+-")
    parts = re.findall(r"\d+", signless)
    if kind in {"date", "time"} or any(separator in signless for separator in ":/-"):
        return tuple(part if len(part) > 1 and part.startswith("0") else "" for part in parts)
    if re.fullmatch(r"\d+", signless) is not None:
        return (signless if len(signless) > 1 and signless.startswith("0") else "",)
    grouped = re.fullmatch(r"(?P<whole>\d{1,3}(?:[.,]\d{3})+)(?:[.,]\d+)?", signless)
    if grouped is not None:
        first = re.match(r"\d+", grouped.group("whole"))
        value = first.group(0) if first is not None else ""
        return (value if len(value) > 1 and value.startswith("0") else "",)
    decimal = re.fullmatch(r"(?P<whole>\d+)[.,]\d+", signless)
    if decimal is not None:
        whole = decimal.group("whole")
        return (whole if len(whole) > 1 and whole.startswith("0") else "",)
    return tuple(part if len(part) > 1 and part.startswith("0") else "" for part in parts)


def _literal_number_format_bindings(
    text: str,
) -> tuple[dict[tuple[int, int], tuple[str, ...]], frozenset[int]]:
    zeroes: dict[tuple[int, int], tuple[str, ...]] = {}
    explicit_plus_offsets: set[int] = set()
    value_offset = 0
    for mention in _semantic_number_mentions(text):
        width = len(mention.values)
        raw = text[mention.start : mention.end]
        if _NUMBER.fullmatch(raw) is not None:
            zeroes[(value_offset, width)] = _literal_zero_signature(raw, mention.kind)
            if raw.startswith("+"):
                explicit_plus_offsets.add(value_offset)
        value_offset += width
    return zeroes, frozenset(explicit_plus_offsets)


@_scanned_once
def _unit_mentions(text: str) -> tuple[_UnitMention, ...]:
    numbers = _semantic_number_mentions(text)
    mentions: list[_UnitMention] = []
    for match in _UNIT.finditer(text):
        group = match.lastgroup
        if group is None:
            raise SafetyError("changed_unit")
        unit = _UNIT_CANONICAL[group]
        # SI metre is lowercase; standalone uppercase M commonly names a variable.
        if group == "m" and match.group(0) == "M":
            continue
        number_bound = any(
            (
                mention.end <= match.start()
                and match.start() - mention.end <= 48
                and _same_clause(text, mention.end, match.start())
                and re.fullmatch(r"[\s,()\[\]{}–—-]*", text[mention.end : match.start()]) is not None
            )
            or (
                mention.start >= match.end()
                and mention.start - match.end() <= 32
                and _same_clause(text, match.end(), mention.start)
                and re.fullmatch(r"[\s,()\[\]{}–—-]*", text[match.end() : mention.start]) is not None
            )
            for mention in numbers
        )
        if not number_bound and unit not in {"eur/m2", "kwh/m2a"}:
            continue
        mentions.append(_UnitMention(match.start(), match.end(), unit))
    return tuple(mentions)


def _unit_anchors(text: str) -> Counter[str]:
    return Counter(mention.unit for mention in _unit_mentions(text))


def _semantic_anchors(text: str) -> Counter[str]:
    return Counter(
        _SEMANTIC_FORMS[token.casefold()] for token in _WORD.findall(text) if token.casefold() in _SEMANTIC_FORMS
    )


def _explicit_filler_ranges(text: str) -> tuple[tuple[int, int], ...]:
    """Return only acoustically clear or pause-delimited filler spans.

    Several prompt examples (notably ``um``, ``also``, ``you know`` and
    ``I mean``) are ordinary content in other positions.  Treating their words
    as a global deletion allowlist would silently permit semantic truncation.
    """

    words = list(_WORD.finditer(text))
    normalized = [_normalize_word(match.group(0)) for match in words]
    ranges = [
        (match.start(), match.end())
        for match, word in zip(words, normalized, strict=True)
        if word in _ACOUSTIC_FILLER_WORDS
    ]
    pause_characters = frozenset(",;:—–-()[]")
    for sequence in _PAUSED_FILLER_SEQUENCES:
        width = len(sequence)
        for index in range(len(words) - width + 1):
            if tuple(normalized[index : index + width]) != sequence:
                continue
            start = words[index].start()
            end = words[index + width - 1].end()
            if any(
                text[words[offset].end() : words[offset + 1].start()].strip()
                for offset in range(index, index + width - 1)
            ):
                continue
            left = text[:start].rstrip()
            right = text[end:].lstrip()
            if (not left or left[-1] in pause_characters) and (
                not right or right[0] in pause_characters or right[0] in ".!?"
            ):
                ranges.append((start, end))
    return tuple(sorted(set(ranges)))


def _self_correction_ranges(text: str) -> tuple[tuple[int, int], ...]:
    signal = re.compile(r"\b(?:nein|ich\s+meine|besser\s+gesagt|korrektur)\b", re.IGNORECASE)
    ranges: list[tuple[int, int]] = []
    for match in signal.finditer(text):
        clause_breaks = [item.end() for item in _CLAUSE_BREAK.finditer(text, 0, match.start())]
        clause_start = clause_breaks[-1] if clause_breaks else 0
        delimiters = list(re.finditer(r"[,;:]|[—–]", text[clause_start : match.start()]))
        if not delimiters:
            continue
        delimiter = delimiters[-1]
        wrong_end = clause_start + delimiter.start()
        delimiter_end = clause_start + delimiter.end()
        if text[delimiter_end : match.start()].strip():
            continue
        trailing = re.match(r"\s*[,;:—–-]\s*", text[match.end() :])
        if trailing is None:
            continue
        end = match.end() + trailing.end()
        correction_end_match = _CLAUSE_BREAK.search(text, end)
        correction_end = correction_end_match.start() if correction_end_match is not None else len(text)
        correction_words = list(_NUMERIC_OR_WORD.finditer(text, end, correction_end))
        wrong_words = list(_NUMERIC_OR_WORD.finditer(text, clause_start, wrong_end))
        if not correction_words or not wrong_words:
            continue
        correction_first = _normalize_word(correction_words[0].group(0))
        same_lead = [item for item in wrong_words if _normalize_word(item.group(0)) == correction_first]
        if same_lead:
            wrong_start = same_lead[-1].start()
        else:
            wrong_last = _normalize_word(wrong_words[-1].group(0))
            if _german_number_value(wrong_last) is None or _german_number_value(correction_first) is None:
                continue
            wrong_start = wrong_words[-1].start()
        ranges.append((wrong_start, end))
    selected: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if selected and start <= selected[-1][1]:
            selected[-1] = (selected[-1][0], max(end, selected[-1][1]))
        else:
            selected.append((start, end))
    return tuple(selected)


def _without_self_corrections(text: str) -> str:
    output = text
    for start, end in reversed(_self_correction_ranges(text)):
        output = f"{output[:start]} {output[end:]}"
    return output


def _normalize_word(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().replace("ß", "ss")


def _clause_breaks(text: str, excluded_ranges: Iterable[tuple[int, int]]) -> tuple[int, ...]:
    """Return the ascending positions of break characters outside the ranges."""

    excluded = _Spans(excluded_ranges)
    return tuple(
        match.start() for match in _CLAUSE_BREAK.finditer(text) if not excluded.overlap(match.start(), match.end())
    )


def _break_between(breaks: tuple[int, ...], start: int, end: int) -> bool:
    index = bisect_left(breaks, start)
    return index < len(breaks) and breaks[index] < end


@_scanned_once
def _clause_breaks_outside_numbers(text: str) -> tuple[int, ...]:
    return _clause_breaks(text, (*(match.span() for match in _NUMBER.finditer(text)), *_legal_reference_ranges(text)))


def _has_clause_break(text: str, left: int, right: int) -> bool:
    start, end = sorted((left, right))
    return _break_between(_clause_breaks_outside_numbers(text), start, end)


def _same_clause(text: str, left: int, right: int) -> bool:
    return not _has_clause_break(text, left, right)


def _without_explicit_fillers(text: str) -> str:
    output = text
    for start, end in reversed(_explicit_filler_ranges(text)):
        output = f"{output[:start]} {output[end:]}"
    return output
