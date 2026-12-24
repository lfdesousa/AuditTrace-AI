"""The pages a PDF index run skipped, and whether their old chunks may go.

A re-index removes the chunks the new run did not write. For a page the run
SKIPPED that is only right when the cause is deterministic: the same file under
the same settings skips it again (#508 r8). Every other cause (a parse timeout,
OCR disabled or without text, an image-probe error, an unknown redaction policy)
keeps the earlier chunks, and a later clean re-index replaces them. A cause that
is not in :data:`REMOVING_SKIP_CAUSES` keeps: the default is to delete nothing.
"""

from __future__ import annotations

#: The closed set of skip causes that remove a skipped page's earlier chunks.
REMOVING_SKIP_CAUSES: frozenset[str] = frozenset(
    {"redaction_rejected", "max_page_text"}
)


class PageSkips:
    """The pages of ONE document whose earlier chunks this run must keep."""

    def __init__(self) -> None:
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

    def keeps(self, number: int) -> bool:
        """Whether the earlier chunks of page *number* stay."""
        return number in self._pages or (
            self._from is not None and number >= self._from
        )
