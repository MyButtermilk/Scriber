"""Inspect the rendered, synthetic Scriber workspace through Chromium's own accessibility tree."""

from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scripts.measure_history_scroll_baseline import CdpClient

CONTROL_ROLES = {
    "button",
    "checkbox",
    "combobox",
    "link",
    "menuitem",
    "radio",
    "searchbox",
    "slider",
    "spinbutton",
    "switch",
    "tab",
    "textbox",
}


def control_names(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Report roles only. Never copy a text value or accessible name into the report."""
    count = 0
    unnamed: Counter[str] = Counter()
    for node in nodes:
        role = node.get("role", {}).get("value", "")
        if node.get("ignored") or role not in CONTROL_ROLES:
            continue
        count += 1
        if not node.get("name", {}).get("value", "").strip():
            unnamed[role] += 1
    return {"controls": count, "unnamed": dict(unnamed)}


@lru_cache(maxsize=256)
def rgb(value: str) -> tuple[float, ...] | None:
    # Chromium serializes color-mix(in srgb, ...) with fractional channels.
    if value.startswith("color(srgb ") and value.endswith(")"):
        channels, _, alpha = value.removeprefix("color(srgb ")[:-1].partition("/")
        try:
            values = tuple(float(part) * 255 for part in channels.split())
            if len(values) != 3 or not all(0 <= channel <= 255 for channel in values):
                return None
            return (*values, float(alpha)) if alpha else values
        except ValueError:
            return None
    if not value.startswith(("rgb(", "rgba(")):
        return None
    return tuple(map(float, re.findall(r"[\d.]+", value)))


def luminance(channels: tuple[float, ...]) -> float:
    def linear(channel: float) -> float:
        value = channel / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    return sum(weight * linear(channel) for weight, channel in zip((0.2126, 0.7152, 0.0722), channels, strict=True))


def text_contrast(color: str, background: str, opacity: float) -> float | None:
    foreground = rgb(color)
    backdrop = rgb(background)
    if not foreground or len(foreground) not in (3, 4) or not backdrop or len(backdrop) != 3:
        return None
    if len(foreground) == 4:
        opacity *= foreground[3]
    blended = tuple(opacity * fg + (1 - opacity) * bg for fg, bg in zip(foreground[:3], backdrop, strict=True))
    light, dark = sorted((luminance(blended), luminance(backdrop)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def inspect_contrast(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Only score text for which Chrome reports a blended background. Skip inactive controls."""
    document = snapshot["documents"][0]
    nodes, layout, strings = document["nodes"], document["layout"], snapshot["strings"]
    issues = []
    checked = 0

    def attributes(index: int) -> dict[str, str]:
        pairs = nodes["attributes"][index]
        return {strings[key]: strings[value] for key, value in zip(pairs[::2], pairs[1::2], strict=True)}

    def skip_text(index: int) -> bool:
        while index >= 0:
            attrs = attributes(index)
            if "sr-only" in attrs.get("class", "").split():
                return True
            if "disabled" in attrs or attrs.get("aria-disabled") == "true" or "inert" in attrs:
                return True
            index = nodes["parentIndex"][index]
        return False

    for pos, bg in enumerate(layout["blendedBackgroundColors"]):
        if bg < 0:
            continue
        node = layout["nodeIndex"][pos]
        color, size, weight = (strings[index] for index in layout["styles"][pos])
        ratio = text_contrast(color, strings[bg], layout["textColorOpacities"][pos])
        if ratio is None or skip_text(node):
            continue
        checked += 1
        pixels = float(size.removesuffix("px"))
        required = 3 if pixels >= 24 or (float(weight) >= 700 and pixels >= 18.666) else 4.5
        if ratio < required:
            issue = {
                "element": strings[nodes["nodeName"][node]] + "." + attributes(node).get("class", "")[:70],
                "color": color,
                "background": strings[bg],
                "ratio": round(ratio, 2),
                "required": required,
            }
            if issue not in issues:
                issues.append(issue)
    return {"textSamples": checked, "contrast": issues}


async def press_key(cdp: CdpClient, key: str, virtual_key: int, *, modifiers: int = 0) -> None:
    code = "Key" + key.upper() if len(key) == 1 else key
    for event_type in ("keyDown", "keyUp"):
        await cdp.call(
            "Input.dispatchKeyEvent",
            {
                "type": event_type,
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": virtual_key,
                # Chromium activates native buttons on the generated keypress.
                **({"text": "\r"} if key == "Enter" and event_type == "keyDown" else {}),
                "modifiers": modifiers,
            },
            timeout=5,
        )


async def inspect_keyboard(cdp: CdpClient, *, anchor_id: str | None = None) -> dict[str, Any]:
    """Leave a deep link, or skip the navigation on a normal page, with real keyboard events."""
    route = await cdp.evaluate("location.pathname + location.hash")
    if anchor_id:
        focused = await cdp.evaluate("document.activeElement?.id")
        if focused != anchor_id:
            return {"ok": False, "initialFocus": focused, "expected": anchor_id}
        entry = {"initialFocus": focused}
    else:
        await press_key(cdp, "Tab", 9)
        skip_visible = await cdp.evaluate("""(() => {
            const node = document.activeElement;
            const rect = node.getBoundingClientRect();
            return node.matches('a[href="#main-content"]:focus-visible') && rect.width > 20
                && node.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
        })()""")
        if not skip_visible:
            return {"ok": False, "skipVisible": False}
        await press_key(cdp, "Enter", 13)
        main = await cdp.evaluate("document.activeElement?.id === 'main-content'")
        entry = {"skipVisible": skip_visible, "main": main}
        if not main:
            return {"ok": False, **entry}
    await press_key(cdp, "Tab", 9)
    control = await cdp.evaluate("""(() => {
        const node = document.activeElement;
        const rect = node.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
        return {
            inMain: !!node.closest('main') && node.matches(':focus-visible'),
            visible: rect.width > 1 && rect.height > 1 && node.contains(hit),
            tag: node.tagName,
            anchor: node.closest('main [id]:focus-within[tabindex="-1"]')?.id,
        };
    })()""")
    same_route = route == await cdp.evaluate("location.pathname + location.hash")
    return {
        "ok": same_route
        and control["inMain"]
        and control["visible"]
        and (not anchor_id or control.get("anchor") == anchor_id),
        **entry,
        "sameRoute": same_route,
        "control": control,
    }


async def inspect_accessibility(cdp: CdpClient) -> dict[str, Any]:
    tree = await cdp.call("Accessibility.getFullAXTree")
    controls = control_names(tree["nodes"])
    snapshot = await cdp.call(
        "DOMSnapshot.captureSnapshot",
        {
            "computedStyles": ["color", "font-size", "font-weight"],
            "includeBlendedBackgroundColors": True,
            "includeTextColorOpacities": True,
        },
    )
    media = await cdp.evaluate("""(() => {
      // Let Chrome resolve the reset's oklab() color and alpha in sRGB.
      const pixel = new OffscreenCanvas(1, 1).getContext('2d', { willReadFrequently: true });
      function rgb(color) {
        if (color.startsWith('rgb')) return color;
        pixel.clearRect(0, 0, 1, 1);
        pixel.fillStyle = color;
        pixel.fillRect(0, 0, 1, 1);
        const [r, g, b, a] = pixel.getImageData(0, 0, 1, 1).data;
        return a === 255 ? `rgb(${r}, ${g}, ${b})` : `rgba(${r}, ${g}, ${b}, ${a/255})`;
      }
      return {
        // Placeholder text lives in the user-agent shadow tree. Measure its
        // pseudo-element explicitly when it sits on a known flat background.
        hints: Array.from(document.querySelectorAll('input:placeholder-shown, textarea:placeholder-shown'))
          .filter(field => field.clientWidth && !field.matches(':disabled, [aria-disabled=true]'))
          .map(field => {
            const hint = getComputedStyle(field, '::placeholder');
            for (let node = field; node; node = node.parentElement) {
              const style = getComputedStyle(node);
              if (style.backgroundImage !== 'none') return null;
              if (style.backgroundColor === 'rgba(0, 0, 0, 0)') continue;
              return { color: rgb(hint.color), background: rgb(style.backgroundColor), opacity: Number(hint.opacity) };
            }
          }).filter(Boolean),
        forcedColors: matchMedia('(forced-colors: active)').matches,
        reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches,
        animations: document.getAnimations().filter(a => a.playState === 'running')
          .map(a => a.animationName || a.transitionProperty || 'other').slice(0, 10)
      };
    })()""")
    report = inspect_contrast(snapshot)
    hints = media.pop("hints")
    report["inputHints"] = 0
    for hint in hints:
        ratio = text_contrast(**hint)
        if ratio is None:
            continue
        report["inputHints"] += 1
        if ratio < 4.5:
            report["contrast"].append({"element": "::placeholder", **hint, "ratio": round(ratio, 2), "required": 4.5})
    return {**controls, **media, **report}
