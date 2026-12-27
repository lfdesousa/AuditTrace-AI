"""CURATOR-SEMANTIC-NEW-SAVE-DEAD: the memory form's ``required`` flags follow the layer.

``#memFormFilename`` carried a static ``required`` while its wrap is hidden on the Semantic
layer, so the browser refused every Semantic save without showing anything (an invalid control
that cannot be focused). These pins read ``webui/index.html`` as text; the browser behaviour
itself is measured by a browser run in headless Chromium outside the suite, not here.

Neuters (each must turn the named test RED):
- put ``required`` back on any control inside ``<form id="memForm">`` -> test 1;
- delete one of the three ``.required =`` lines, or change its right-hand side -> test 2;
- set ``.required`` anywhere else in the page script -> test 3;
- wrap the three lines in ``if (memFormMode === 'new') { }`` or in ``/* */`` -> test 2
  (the flags must be set on every open, New and Edit).
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "webui" / "index.html"
FORM_ID = "memForm"
OPEN_FORM_HEADER = "function memoryOpenForm(mode, key) {"
REQUIRED_LINES = [
    "$('memFormFilename').required = !isSemantic;",
    "$('memFormCollection').required = isSemantic;",
    "$('memFormDocumentId').required = isSemantic;",
]
# Raw text, with the function body's two-space indentation: the three writes sit directly
# before the Semantic key wrap's toggle, at the top level of memoryOpenForm.
EVERY_OPEN_BLOCK = """\
  $('memFormFilename').required = !isSemantic;
  $('memFormCollection').required = isSemantic;
  $('memFormDocumentId').required = isSemantic;
  $('memFormSemanticKeyWrap').classList.toggle('hidden', !(isSemantic));
"""
_SCRIPT_BLOCK = re.compile(
    r"<script\b[^>]*>(.*?)</script[^>]*>", re.DOTALL | re.IGNORECASE
)


class _FormControls(HTMLParser):
    """Collect (id, has ``required``) for every control inside one form."""

    def __init__(self, form_id: str) -> None:
        super().__init__()
        self._form_id = form_id
        self._inside = False
        self.forms_seen = 0
        self.controls: list[tuple[str | None, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if tag == "form" and found.get("id") == self._form_id:
            self._inside = True
            self.forms_seen += 1
        elif self._inside and tag in ("input", "textarea", "select"):
            self.controls.append((found.get("id"), "required" in found))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._inside = False


def _controls() -> list[tuple[str | None, bool]]:
    parser = _FormControls(FORM_ID)
    parser.feed(PAGE.read_text())
    parser.close()
    assert parser.forms_seen == 1, (
        f"expected one <form id={FORM_ID!r}>, got {parser.forms_seen}"
    )
    return parser.controls


def _script_lines() -> list[str]:
    blocks = _SCRIPT_BLOCK.findall(PAGE.read_text())
    assert len(blocks) == 1, f"expected one inline script, got {len(blocks)}"
    return [line.strip() for line in blocks[0].splitlines()]


def _open_form_lines() -> list[str]:
    lines = _SCRIPT_BLOCK.findall(PAGE.read_text())[0].splitlines()
    start = lines.index(OPEN_FORM_HEADER)
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return [line.strip() for line in lines[start : end + 1]]


def test_no_memory_form_control_is_required_in_the_markup() -> None:
    """A static ``required`` cannot follow the layer; every wrap in this form can be hidden."""
    controls = _controls()
    assert {"memFormFilename", "memFormCollection", "memFormDocumentId"} <= {
        control_id for control_id, _ in controls
    }, "the parser must see the three key fields (positive control)"
    static = [control_id for control_id, required in controls if required]
    assert static == [], f"static required inside #{FORM_ID}: {static}"


def test_open_form_sets_required_from_the_layer() -> None:
    """``memoryOpenForm`` sets the three flags, each once, from ``isSemantic``, on EVERY open."""
    written = [line for line in _open_form_lines() if ".required" in line]
    assert written == REQUIRED_LINES
    found = PAGE.read_text().count(EVERY_OPEN_BLOCK)
    assert found == 1, (
        f"the unconditional required block occurs {found} times, expected 1"
    )


def test_nothing_else_in_the_page_writes_required() -> None:
    """One writer: a second place setting ``.required`` could disagree with the layer."""
    written = [line for line in _script_lines() if ".required" in line]
    assert written == REQUIRED_LINES
