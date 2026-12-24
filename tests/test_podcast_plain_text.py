import random
import re
from html import unescape

import pytest

from src.podcasts import feeds


def _previous(value: str, limit: int = 1600) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value or "")).split())[:limit]


def test_plain_text_matches_the_direct_tag_expression() -> None:
    source = random.Random(20261224)
    pieces = ["<", ">", "<p>", "</p>", "a", " ", "&amp;", "&lt;", "&", "lt;", "\n", "<br/", "ü", "3 < 4"]
    for _ in range(3000):
        value = "".join(source.choices(pieces, k=source.randint(0, 14)))
        assert feeds._plain(value, 12) == _previous(value, 12), value
    assert feeds._plain("") == ""


def test_text_without_a_closing_bracket_is_never_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    searched: list[str] = []

    class Expressions:
        @staticmethod
        def sub(pattern: str, replacement: str, value: str) -> str:
            searched.append(value)
            return re.sub(pattern, replacement, value)

    monkeypatch.setattr(feeds, "re", Expressions)
    assert feeds._plain("<b>Folge</b> " + "<" * 5000, 7) == "Folge <"
    assert searched == ["<b>Folge</b>"]
