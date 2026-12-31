"""The mapping between an image and its address in one source."""

from __future__ import annotations

from abc import ABC, abstractmethod

from audittrace.services.image_store.abstract.image_ref import ImageRef


class SourceLocator(ABC):
    """Build, parse and format references of one scheme."""

    @property
    @abstractmethod
    def scheme(self) -> str:
        """The URI scheme."""

    @abstractmethod
    def locate(
        self,
        *,
        image_id: str,
        tier: str,
        owner: str,
        rendition: str,
        extension: str,
    ) -> ImageRef:
        """The reference of one rendition; a value outside the closed sets is refused."""

    @abstractmethod
    def parse(self, uri: str) -> ImageRef:
        """The reference a URI names, or a refusal."""

    @abstractmethod
    def format(self, ref: ImageRef) -> str:
        """The URI of a reference."""
