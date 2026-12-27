"""The family of products of one source scheme."""

from __future__ import annotations

from abc import ABC, abstractmethod

from audittrace.services.image_store.abstract.change_feed import ChangeFeed
from audittrace.services.image_store.abstract.image_store import ImageStore
from audittrace.services.image_store.abstract.source_locator import SourceLocator


class ImageStoreFactory(ABC):
    """One family, one scheme."""

    @property
    @abstractmethod
    def scheme(self) -> str:
        """The URI scheme of every product."""

    @abstractmethod
    def create_store(self) -> ImageStore:
        """The object operations."""

    @abstractmethod
    def create_change_feed(self) -> ChangeFeed:
        """The change feed."""

    @abstractmethod
    def create_locator(self) -> SourceLocator:
        """The address mapping."""
