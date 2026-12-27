"""What changed in a source since a cursor."""

from __future__ import annotations

from abc import ABC, abstractmethod

from audittrace.services.image_store.abstract.change_batch import ChangeBatch


class ChangeFeed(ABC):
    """A pull feed."""

    @abstractmethod
    def changes(self, cursor: str | None) -> ChangeBatch:
        """The changes after ``cursor``."""
