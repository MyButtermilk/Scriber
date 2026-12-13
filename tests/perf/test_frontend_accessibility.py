"""Tests for the synthetic workspace checks. No browser required."""

from typing import Any

import pytest

from scripts.frontend_accessibility import control_names, inspect_contrast, text_contrast

BLACK = "rgb(0, 0, 0)"
WHITE = "rgb(255, 255, 255)"


def test_accessible_names_ignore_hidden_controls_and_do_not_return_content() -> None:
    nodes = [
        {"role": {"value": "textbox"}, "name": {"value": "Private text"}},
        {"role": {"value": "combobox"}, "name": {"value": " "}},
        {"role": {"value": "combobox"}},
        {"role": {"value": "button"}, "ignored": True},
        {"role": {"value": "StaticText"}},
    ]
    assert control_names(nodes) == {"controls": 3, "unnamed": {"combobox": 2}}


def test_blended_color_ratio_uses_both_alpha_and_text_opacity() -> None:
    assert text_contrast(BLACK, WHITE, 1) == pytest.approx(21)
    assert text_contrast(BLACK, WHITE, 0) == pytest.approx(1)
    assert text_contrast(WHITE, BLACK, 1) == pytest.approx(21)
    assert text_contrast("rgba(0, 0, 0, 0.5)", WHITE, 0.4) == pytest.approx(
        text_contrast("rgb(204, 204, 204)", WHITE, 1)
    )
    assert text_contrast(BLACK, "rgba(255, 255, 255, 0.5)", 1) is None
    assert text_contrast("currentColor", WHITE, 1) is None


def test_srgb_mixed_colors_use_unit_channels_and_alpha() -> None:
    assert text_contrast("color(srgb 0.6 0.6 0.6)", WHITE, 1) == pytest.approx(
        text_contrast("rgb(153, 153, 153)", WHITE, 1)
    )
    assert text_contrast("color(srgb 0 0 0 / 0.5)", "color(srgb 1 1 1)", 0.4) == pytest.approx(
        text_contrast("rgb(204, 204, 204)", WHITE, 1)
    )
    assert text_contrast("color(display-p3 1 1 1)", BLACK, 1) is None
    assert text_contrast("color(srgb 1 none 0)", BLACK, 1) is None


def snapshot(size: int, weight: int, *, parent: str = "title", backdrop: int = 0) -> dict[str, Any]:
    return {
        "strings": [
            WHITE,
            "rgb(140, 140, 140)",
            f"{size}px",
            str(weight),
            "DIV",
            "SPAN",
            "class",
            parent,
            "disabled",
            "",
        ],
        "documents": [
            {
                "nodes": {"attributes": [[6, 7], []], "nodeName": [4, 5], "parentIndex": [-1, 0]},
                "layout": {
                    "nodeIndex": [0, 1],
                    "styles": [[], [1, 2, 3]],
                    "blendedBackgroundColors": [-1, backdrop],
                    "textColorOpacities": [1.0, 1.0],
                },
            }
        ],
    }


@pytest.mark.parametrize("size,weight,large", [(24, 400, True), (23, 400, False), (19, 700, True), (18, 700, False)])
def test_threshold_depends_on_actual_size_and_weight(size: int, weight: int, large: bool) -> None:
    report = inspect_contrast(snapshot(size, weight))
    assert report["textSamples"] == 1
    assert bool(report["contrast"]) is not large


def test_ignore_missing_backdrop_hidden_labels_and_disabled_ancestors() -> None:
    inactive = snapshot(14, 500)
    inactive["documents"][0]["nodes"]["attributes"][0] = [8, 9]
    for data in (inactive, snapshot(14, 500, parent="title sr-only"), snapshot(14, 500, backdrop=-1)):
        assert inspect_contrast(data) == {"textSamples": 0, "contrast": []}
