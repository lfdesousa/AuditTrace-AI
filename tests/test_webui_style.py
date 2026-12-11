"""Style guards for ``webui/index.html`` (WEBUI-CURATOR-TOOL item 5(e), style only).

Destination in the repo: ``tests/test_webui_style.py``. Stdlib + pytest only.
The reference point is ``webui/console-palette.json``: the console's colour values
copied from the LibreChat fork at the commit named inside the file, plus the two
font stacks of this page. These tests prove the page equals that file; they
cannot see the fork itself. The page loads no font file (no ``@font-face``).

Every guard reads the whole file (head, body and the script text) and ignores
letter case: HTML tag and attribute names, CSS property names, at-rules and
functions are case-insensitive, so ``<LINK>``, ``STYLE=`` and ``URL(`` count.
The one permitted resource is the tab icon: one lower-case ``<link rel="icon">``
whose ``data:`` URI decodes to the pinned logo.

These are text guards over a list of carriers. They do not run the script and
do not prove that the page loads nothing or writes no style: a script that
builds a name from pieces, or uses a carrier that is not listed, is not seen.
For network loads the hosted page's Content-Security-Policy is the backstop.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

WEBUI = Path(__file__).resolve().parents[1] / "webui"
PAGE = WEBUI / "index.html"
PALETTE = WEBUI / "console-palette.json"

USE = r"rgb\(var\(--([a-z0-9-]+)\)(?: / (?:0?\.\d+|1))?\)"
COLOUR_LITERAL = re.compile(
    r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(", re.I
)
COLOUR_PROPERTY = re.compile(
    r"^(?:color|background|background-color"
    r"|border(?:-(?:top|right|bottom|left))?(?:-color)?"
    r"|outline(?:-color)?|box-shadow|fill|stroke|caret-color|accent-color)$",
    re.I,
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
STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.S | re.I)
INLINE_STYLE = re.compile(r"\bstyle\s*=", re.I)
SCRIPT_STYLE = re.compile(
    r"\.style\b|cssText|attributeStyleMap|\bsetProperty\b"
    r"|setAttribute\(\s*['\"`]style|\[\s*['\"`]style\b",
    re.I,
)
LOADS = re.compile(
    r"@import\b|(?<![A-Za-z0-9_$.])(?<!new )url\(|\bimage(?:-set)?\("
    r"|\b(?:src(?:set)?|ping)\s*=|http-equiv",
    re.I,
)
TAG = re.compile(r"<([A-Za-z][A-Za-z0-9-]*)")
LINK = re.compile(r"<link\b[^>]*>", re.S | re.I)
ATTRIBUTE = re.compile(r'\s+([a-z-]+)="([^"]*)"')
ALLOWED_TAGS = frozenset(
    "a body button circle code div form g h1 h2 h3 head html input label layer link"
    " meta p path pre rect script span style svg table tbody td textarea th thead"
    " title tr".split()
)
ICON_PREFIX = "data:image/svg+xml,"
LOGO_SHAPES_SHA256 = "cf872fb0dea51518e96558250ad063439cf35af0cf3a713e9dfcdca6320a1675"
HEADING_WEIGHT = "600"
HEADINGS = ("h1", ".modal h3")
FONT_INHERIT = ("input", "select", "textarea")


@pytest.fixture(scope="module")
def page() -> str:
    return PAGE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def style(page: str) -> str:
    blocks = STYLE_BLOCK.findall(page)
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
            out[name.strip().lower()] = " ".join(value.split())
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


def _hits(pattern: re.Pattern[str], page: str) -> list[str]:
    """Every match as ``l.<line> <text>``, over the whole file."""
    return [
        f"l.{page.count(chr(10), 0, m.start()) + 1} {m.group(0)}"
        for m in pattern.finditer(page)
    ]


def _shapes(node: ET.Element) -> list[Any]:
    """An SVG tree as nested lists: tag, attributes, text, children."""
    children = [_shapes(child) for child in node]
    return [node.tag, sorted(node.attrib.items()), (node.text or "").strip(), children]


def _icon_problems(page: str) -> list[str]:
    """Why the page's link tags are not exactly the one permitted tab icon."""
    links = LINK.findall(page)
    if len(links) != 1:
        return [f"expected exactly one link tag, found {len(links)}"]
    tag = links[0]
    attributes = ATTRIBUTE.findall(tag)
    values = dict(attributes)
    href = values.get("href", "")
    problems = []
    if not tag.startswith("<link "):
        problems.append("the tag is not written as lower-case <link")
    if page.index(tag) > page.lower().index("</head>"):
        problems.append("the link tag is not in the head")
    if ATTRIBUTE.sub("", tag).lower() != "<link>" or len(attributes) != len(values):
        problems.append("attributes must be lower-case, double-quoted and unique")
    if sorted(values) != ["href", "rel", "type"]:
        problems.append(f"attributes are {sorted(values)}, not href, rel, type")
    if values.get("rel") != "icon" or values.get("type") != "image/svg+xml":
        problems.append("rel is not icon or type is not image/svg+xml")
    if not href.startswith(ICON_PREFIX):
        return [*problems, f"href does not start with {ICON_PREFIX}"]
    try:
        shapes = _shapes(ET.fromstring(unquote(href[len(ICON_PREFIX) :])))
    except ET.ParseError as exc:
        return [*problems, f"the icon is not well-formed SVG: {exc}"]
    canonical = json.dumps(shapes, separators=(",", ":")).encode("utf-8")
    if hashlib.sha256(canonical).hexdigest() != LOGO_SHAPES_SHA256:
        problems.append("the icon's shapes differ from the pinned logo")
    return problems


def test_no_inline_style_attribute(page: str) -> None:
    """No ``style=`` in any spelling: markup or JS-built markup. Allowed: none."""
    hits = _hits(INLINE_STYLE, page)
    assert hits == [], f"inline style attributes: {hits}"


def test_no_script_style_property_write(page: str) -> None:
    """Visibility is toggled with the ``hidden`` class, never a style write.

    Read as text: ``.style``, ``["style"]``, ``cssText``, ``setProperty``,
    ``attributeStyleMap`` and ``setAttribute("style"``. No policy of the hosted
    page stops these writes, so this list is the only guard for them.
    """
    hits = _hits(SCRIPT_STYLE, page)
    assert hits == [], f"script writes element styles: {hits}"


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


def test_no_external_resource(page: str, style: str) -> None:
    """No load carrier this guard reads; the one link tag is the pinned icon.

    Read as text: ``@import``, ``url(``, ``image(``, ``image-set(``, ``src=``,
    ``srcset=``, ``ping=``, ``http-equiv``, any element outside ``ALLOWED_TAGS``
    (so no ``img``, ``iframe``, ``object`` …) and any backslash in the style
    block, because a CSS escape can spell each of these names. A list of
    carriers, not a proof that nothing is loaded.
    """
    hits = _hits(LOADS, page)
    assert hits == [], f"resource loads: {hits}"
    assert "\\" not in style, "backslash (a CSS escape) in the style block"
    tags = {name.lower() for name in TAG.findall(page)}
    assert tags <= ALLOWED_TAGS, f"elements not allowed: {sorted(tags - ALLOWED_TAGS)}"
    problems = _icon_problems(page)
    assert problems == [], f"tab icon: {problems}"


def test_no_font_file_is_loaded(style: str) -> None:
    """No ``@font-face``, no ``url()`` in the style block, no ``webui/fonts``.

    The hosted page runs under ``font-src 'none'``; a font rule would be
    blocked there and would make the local and the hosted page differ.
    """
    assert "@font-face" not in style.lower()
    assert re.findall(r"(?<![A-Za-z0-9_])url\(", style, re.I) == []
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
