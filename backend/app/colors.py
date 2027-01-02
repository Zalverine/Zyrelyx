"""Colour maths for contrast fixes (WCAG 2.x relative luminance) and CSS token lookup."""

from __future__ import annotations

import colorsys
import re

HEX = re.compile(r"^#([0-9a-f]{3}|[0-9a-f]{6})$", re.I)
RGB = re.compile(r"^rgba?\(\s*(\d+)[ ,]+(\d+)[ ,]+(\d+)", re.I)
TOKEN_DECL = re.compile(r"(--[\w-]+)\s*:\s*([^;}{]+)")


def parse_color(value: str) -> tuple[int, int, int] | None:
    v = value.strip().lower()
    m = HEX.match(v)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    m = RGB.match(v)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3))
    named = {"white": (255, 255, 255), "black": (0, 0, 0)}
    return named.get(v)


def to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def _channel(c: int) -> float:
    s = c / 255
    return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4


def luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = (_channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def adjust_to_contrast(
    color: tuple[int, int, int], against: list[tuple[tuple[int, int, int], float]]
) -> tuple[int, int, int] | None:
    """Smallest lightness change to `color` (keeping hue and saturation) that meets every
    (other colour, required ratio) pair. Returns None if no single direction works."""
    if all(contrast(color, other) >= need for other, need in against):
        return color
    # Darken when the other colours are light, lighten when they are dark.
    lights = [luminance(o) > 0.18 for o, _ in against]
    if all(lights):
        step = -0.005
    elif not any(lights):
        step = 0.005
    else:
        return None
    r, g, b = (c / 255 for c in color)
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    while 0.0 <= l <= 1.0:
        l += step
        cand = tuple(round(c * 255) for c in colorsys.hls_to_rgb(h, min(max(l, 0), 1), s))
        if all(contrast(cand, other) >= need + 0.05 for other, need in against):
            return cand
    return None


def find_tokens(files: dict[str, str]) -> dict[str, list[tuple[str, str, str]]]:
    """Map a normalised hex colour to the CSS custom properties that define it.

    Returns {hex: [(file, token name, raw value), ...]}.
    """
    out: dict[str, list[tuple[str, str, str]]] = {}
    for path, text in files.items():
        if not path.endswith((".css", ".scss", ".html")):
            continue
        for name, raw in TOKEN_DECL.findall(text):
            rgb = parse_color(raw)
            # Tailwind's --tw-* are its own working variables, not colours a person chose.
            if rgb and not name.startswith("--tw-"):
                out.setdefault(to_hex(rgb), []).append((path, name, raw.strip()))
    return out
