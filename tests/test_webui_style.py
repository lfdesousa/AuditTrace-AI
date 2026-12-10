"""Style guards for ``webui/index.html`` (WEBUI-CURATOR-TOOL item 5(e), style only).

Destination in the repo: ``tests/test_webui_style.py``. Stdlib + pytest only.
The reference point is ``webui/console-palette.json``: the console's colour values
copied from the LibreChat fork at the commit named inside the file, plus the two
font stacks of this page. These tests prove the page equals that file; they
cannot see the fork itself. The page loads no font file (no ``@font-face``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

WEBUI = Path(__file__).resolve().parents[1] / "webui"
PAGE = WEBUI / "index.html"
PALETTE = WEBUI / "console-palette.json"

USE = r"rgb\(var\(--([a-z0-9-]+)\)(?: / (?:0?\.\d+|1))?\)"
COLOUR_LITERAL = re.compile(
    r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\("
)
COLOUR_PROPERTY = re.compile(
    r"^(?:color|background|background-color"
    r"|border(?:-(?:top|right|bottom|left))?(?:-color)?"
    r"|outline(?:-color)?|box-shadow|fill|stroke|caret-color|accent-color)$"
)
NOT_A_COLOUR = re.compile(
    r"^(?:\d+(?:\.\d+)?(?:px|rem|em|%)?|solid|dashed|none|transparent|inherit"
    r"|currentColor|!important)$"
)
LIGHT_BLOCK = re.compile(r"^\s*:root\s*\{([^}]*)\}", re.M)
DARK_BLOCK = re.compile(
    r"@media \(prefers-color-scheme: dark\)\s*\{\s*:root\s*\{([^}]*)\}\s*\}"
)
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
INLINE_STYLE = re.compile(r"\bstyle\s*=\s*[\"'`]")
SCRIPT_STYLE = re.compile(r"\.style\b|cssText|setAttribute\(\s*['\"]style")
EXTERNAL = re.compile(
    r"<link\b[^>]*>|@import[^;]*;"
    r"|(?<![A-Za-z0-9_])url\(\s*['\"]?(?:https?:)?//[^)]*\)"
    r"|<script[^>]+src=[^>]*>"
)
HEADING_WEIGHT = "600"
HEADINGS = ("h1", ".modal h3")
FONT_INHERIT = ("input", "select", "textarea")


@pytest.fixture(scope="module")
def page() -> str:
    return PAGE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def style(page: str) -> str:
    blocks = re.findall(r"<style>(.*?)</style>", page, re.S)
    assert len(blocks) == 1, f"expected exactly one <style> block, found {len(blocks)}"
    return re.sub(r"/\*.*?\*/", "", blocks[0], flags=re.S)


@pytest.fixture(scope="module")
def palette() -> dict[str, Any]:
    assert PALETTE.is_file(), f"{PALETTE} is missing: no console reference point"
    loaded: dict[str, Any] = json.loads(PALETTE.read_text(encoding="utf-8"))
    return loaded


def _declarations(block: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for decl in block.split(";"):
        if ":" in decl:
            name, value = decl.split(":", 1)
            out[name.strip()] = " ".join(value.split())
    return out


def _rules(style: str) -> str:
    """The style block without its two palette blocks."""
    rest = DARK_BLOCK.sub("", style)
    return LIGHT_BLOCK.sub("", rest, count=1)


def _by_selector(style: str) -> list[tuple[str, dict[str, str]]]:
    """One entry per (single selector, declarations) pair, in source order."""
    out: list[tuple[str, dict[str, str]]] = []
    for selectors, body in RULE.findall(_rules(style)):
        for selector in selectors.split(","):
            out.append((" ".join(selector.split()), _declarations(body)))
    return out


def test_no_inline_style_attribute(page: str) -> None:
    """No ``style="…"`` anywhere: markup or JS-built markup. Allowed list: empty."""
    lines = enumerate(page.splitlines(), 1)
    hits = [n for n, line in lines if INLINE_STYLE.search(line)]
    assert hits == [], f"inline style attributes on lines {hits}"


def test_no_script_style_property_write(page: str) -> None:
    """Visibility is toggled with the ``hidden`` class, never ``el.style.x = …``."""
    head, script = page.split("<script", 1)
    offset = head.count("\n") + 1
    lines = enumerate(script.splitlines())
    hits = [offset + n for n, line in lines if SCRIPT_STYLE.search(line)]
    assert hits == [], f"script writes element styles on lines {hits}"


def test_palette_blocks_equal_the_console_reference(
    style: str, palette: dict[str, Any]
) -> None:
    """Light and dark blocks equal the reference file, name for name."""
    light = LIGHT_BLOCK.search(style)
    dark = DARK_BLOCK.search(style)
    assert light and dark, "palette blocks missing (:root and the dark :root)"
    light_values = {**palette["primitives"], **palette["light"]}
    expected_light = {f"--{k}": v for k, v in light_values.items()}
    expected_dark = {f"--{k}": v for k, v in palette["dark"].items()}
    assert _declarations(light.group(1)) == expected_light
    assert _declarations(dark.group(1)) == expected_dark


def test_every_colour_comes_from_the_palette(
    style: str, palette: dict[str, Any]
) -> None:
    """Outside the palette blocks: no colour literal, only rgb(var(--name))."""
    rules = _rules(style)
    semantic = set(palette["light"])
    stripped = re.sub(USE, "", rules)
    assert COLOUR_LITERAL.findall(stripped) == [], "colour literal outside the palette"
    assert re.findall(r"var\(--", stripped) == [], "var() outside rgb(var(--name))"
    used = set(re.findall(USE, rules))
    assert used <= semantic, f"not semantic console names: {sorted(used - semantic)}"
    assert used == semantic, f"declared but unused: {sorted(semantic - used)}"
    leftovers = []
    for body in re.findall(r"\{([^{}]*)\}", rules):
        for prop, value in _declarations(body).items():
            if COLOUR_PROPERTY.match(prop):
                words = re.sub(USE, "", value).split()
                leftovers += [
                    f"{prop}: {w}" for w in words if not NOT_A_COLOUR.match(w)
                ]
    assert leftovers == [], f"colour values that are not from the palette: {leftovers}"


def test_no_external_resource(page: str) -> None:
    """The page loads nothing from another origin at render time."""
    hits = EXTERNAL.findall(page)
    assert hits == [], f"external resources: {hits}"


def test_no_font_file_is_loaded(style: str) -> None:
    """No ``@font-face``, no ``url()`` in the style block, no ``webui/fonts``.

    The hosted page runs under ``font-src 'none'``; a font rule would be
    blocked there and would make the local and the hosted page differ.
    """
    assert "@font-face" not in style
    assert re.findall(r"(?<![A-Za-z0-9_])url\(", style) == []
    assert not (WEBUI / "fonts").exists()


def test_font_rules_equal_the_reference(style: str, palette: dict[str, Any]) -> None:
    """Every ``font`` shorthand, heading weight and ``font-family`` site is pinned.

    Equalities, not samples: a new shorthand, a changed one or a new family
    site anywhere in the rules reddens this test.
    """
    rules = _by_selector(style)
    font = palette["font"]
    shorthands = [(s, d["font"]) for s, d in rules if "font" in d]
    expected_shorthands = [("body", f"14px/1.45 {font['sans']}")]
    expected_shorthands += [(s, "inherit") for s in FONT_INHERIT]
    assert sorted(shorthands) == sorted(expected_shorthands)
    for heading in HEADINGS:
        weights = [
            d["font-weight"] for s, d in rules if s == heading and "font-weight" in d
        ]
        assert weights == [HEADING_WEIGHT], f"{heading}: {weights}"
    families = [(s, d["font-family"]) for s, d in rules if "font-family" in d]
    expected_families = [(s, font["mono"]) for s in font["mono_selectors"]]
    assert sorted(families) == sorted(expected_families)
