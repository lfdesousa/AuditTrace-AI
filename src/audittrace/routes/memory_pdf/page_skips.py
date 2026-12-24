"""The pages a PDF index run skipped, and whether their old chunks may stay.

A re-index removes the chunks the new run did not write. An earlier chunk of a
SKIPPED page stays only when both hold (#508 r8, r9):

* the skip cause is not in :data:`REMOVING_SKIP_CAUSES` (those are
  deterministic: the same file under the same settings skips the page again);
* the chunk's stored ``document_hash`` is the new file's: the same bytes. A
  changed file (a redacted new version, say) removes the chunk whatever the
  cause, and a chunk with no stored hash counts as changed.

Keeping is for a transient failure on an unchanged file (a parse timeout, OCR
disabled or without text, an image-probe error, an unknown redaction policy).
It is not a promise that a later run replaces the kept chunk: a page that gives
no text on every run keeps its chunk until the file changes.
"""

from __future__ import annotations

#: The closed set of skip causes that remove a skipped page's earlier chunks.
REMOVING_SKIP_CAUSES: frozenset[str] = frozenset(
    {"redaction_rejected", "max_page_text"}
)


class PageSkips:
    """The pages of ONE document whose earlier chunks this run may keep."""

    def __init__(self, document_hash: str) -> None:
        self._document_hash = document_hash
        self._pages: set[int] = set()
        self._from: int | None = None

    def page(self, number: int, cause: str) -> None:
        """Page *number* alone was skipped."""
        if cause not in REMOVING_SKIP_CAUSES:
            self._pages.add(number)

    def rest(self, number: int, cause: str) -> None:
        """The run stopped at page *number*: it and every later page."""
        if cause not in REMOVING_SKIP_CAUSES:
            self._from = number

    def keeps(self, number: int, stored_hash: str | None) -> bool:
        """Whether an earlier chunk of page *number*, written from the file
        with *stored_hash*, stays."""
        return stored_hash == self._document_hash and (
            number in self._pages or (self._from is not None and number >= self._from)
        )
