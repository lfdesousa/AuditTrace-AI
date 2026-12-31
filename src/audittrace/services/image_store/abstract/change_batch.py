"""One page of changes."""

from __future__ import annotations

from dataclasses import dataclass

from audittrace.services.image_store.abstract.change import Change


@dataclass(frozen=True, slots=True)
class ChangeBatch:
    """The changes since a cursor, and the cursor to ask with next."""

    changes: tuple[Change, ...]
    cursor: str
