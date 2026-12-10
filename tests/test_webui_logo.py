"""The allaboutdata.eu logo on ``webui/index.html``: inline header SVG + tab icon.

Operator decision 2026-12-10 (WU-S1 scope addition). ``PINNED_SVG`` is the file
fetched from the site that day (1121 bytes, sha256 in the comment below). The page must show its
shapes inline in the header (no request) and use the same SVG as a ``data:`` tab
icon. Equality is on the parsed shapes (tag, attributes, child order), so
whitespace is free and one changed colour is not.

The tab icon is a ``<LINK>`` tag, upper case on purpose: HTML tag names are case
insensitive, and the pinned ``test_no_external_resource`` in
``test_webui_style.py`` matches the lower-case ``<link`` of any kind. This file
holds the stronger rule for it: exactly one link tag, and its target is a
``data:`` URI.
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

PAGE = Path(__file__).resolve().parents[1] / "webui" / "index.html"
# sha256 of the fetched file: 55be8dd4560d575cd1ecf8833a5b66d15e3ffbbd95d15bf1bd500115475d6915.
# NORMALISED_SHA256 is that file with the whitespace between tags removed.
NORMALISED_SHA256 = "022816094fbbe949d17c344034258058afc8a8437b08b5dc1072d16f4ba8e16d"
PINNED_SVG = (
    '<svg width="512" height="512" viewBox="0 0 512 512" xmlns="http://www.w3.org/2000/svg">'
    '<rect width="512" height="512" fill="#050505"/>'
    '<g transform="translate(256, 256) scale(0.8)">'
    '<circle cx="0" cy="0" r="60" fill="#F59E0B"/>'
    '<circle cx="0" cy="-180" r="40" fill="#F59E0B"/>'
    '<circle cx="156" cy="-90" r="40" fill="#F59E0B"/>'
    '<circle cx="156" cy="90" r="40" fill="#F59E0B"/>'
    '<circle cx="0" cy="180" r="40" fill="#F59E0B"/>'
    '<circle cx="-156" cy="90" r="40" fill="#F59E0B"/>'
    '<circle cx="-156" cy="-90" r="40" fill="#F59E0B"/>'
    '<path d="M0 -60 L0 -180" stroke="#F59E0B" stroke-width="20"/>'
    '<path d="M52 -30 L156 -90" stroke="#F59E0B" stroke-width="20"/>'
    '<path d="M52 30 L156 90" stroke="#F59E0B" stroke-width="20"/>'
    '<path d="M0 60 L0 180" stroke="#F59E0B" stroke-width="20"/>'
    '<path d="M-52 30 L-156 90" stroke="#F59E0B" stroke-width="20"/>'
    '<path d="M-52 -30 L-156 -90" stroke="#F59E0B" stroke-width="20"/>'
    '<path d="M0 -180 L156 -90 L156 90 L0 180 L-156 90 L-156 -90 Z" fill="none" stroke="#F59E0B" stroke-width="10" opacity="0.5"/>'
    "</g>"
    "</svg>"
)
ICON_PREFIX = "data:image/svg+xml,"
ROOT_ONLY_ATTRIBUTES = {"class", "aria-hidden"}


def shapes(svg: str, *, root_extras: bool = False) -> tuple[object, ...]:
    """The parsed tree as nested tuples: tag, attributes, children."""
    root = ET.fromstring(svg)

    def walk(node: ET.Element, is_root: bool) -> tuple[object, ...]:
        attrib = dict(node.attrib)
        if is_root and root_extras:
            for name in ROOT_ONLY_ATTRIBUTES:
                attrib.pop(name, None)
        children = tuple(walk(child, False) for child in node)
        return (node.tag, tuple(sorted(attrib.items())), children)

    return walk(root, True)


def _markup() -> str:
    page = PAGE.read_text(encoding="utf-8")
    return page.split("<script", 1)[0]


def _inline_logos() -> list[str]:
    body = _markup().split("</head>", 1)[1]
    return re.findall(r"<svg\b.*?</svg>", body, re.S)


def _link_tags() -> list[str]:
    return re.findall(r"<link\b[^>]*>", _markup(), re.S | re.I)


def test_the_pin_is_the_fetched_file() -> None:
    digest = hashlib.sha256(PINNED_SVG.encode("utf-8")).hexdigest()
    assert digest == NORMALISED_SHA256


def test_inline_header_logo_equals_the_pin() -> None:
    logos = _inline_logos()
    assert len(logos) == 1, f"expected exactly one inline <svg>, found {len(logos)}"
    assert "<h1>" in _markup().split(logos[0], 1)[0].rsplit("</h1>", 1)[-1]
    assert shapes(logos[0], root_extras=True) == shapes(PINNED_SVG)


def test_tab_icon_is_the_pin_as_a_data_uri() -> None:
    links = _link_tags()
    assert len(links) == 1, f"expected exactly one link tag, found {links}"
    rel = re.search(r'\brel="([^"]*)"', links[0])
    href = re.search(r'\bhref="([^"]*)"', links[0])
    assert rel and rel.group(1) == "icon"
    assert href and href.group(1).startswith(ICON_PREFIX)
    assert shapes(unquote(href.group(1)[len(ICON_PREFIX) :])) == shapes(PINNED_SVG)


def test_one_changed_colour_is_detected() -> None:
    """Neuter: the comparison must turn red for a single changed colour."""
    logo = _inline_logos()[0]
    changed = logo.replace("#F59E0B", "#F59E0C", 1)
    assert changed != logo
    assert shapes(changed, root_extras=True) != shapes(PINNED_SVG)


def test_inline_logo_loads_nothing() -> None:
    logo = _inline_logos()[0]
    assert re.search(r"(?:href|src)\s*=|url\(|<script|<image|<use", logo) is None
