"""The object operations of one source."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from typing import BinaryIO

from audittrace.services.image_store.abstract.image_ref import ImageRef
from audittrace.services.image_store.abstract.image_stat import ImageStat


class ImageStore(ABC):
    """Read, write, stat and delete one object. Readers are context managers."""

    @abstractmethod
    def open_read(self, ref: ImageRef) -> AbstractContextManager[BinaryIO]:
        """A reader of the object; ``ImageNotFoundError`` when it is absent."""

    @abstractmethod
    def write(
        self, ref: ImageRef, stream: BinaryIO, *, length: int, content_type: str
    ) -> None:
        """Store exactly ``length`` bytes of ``stream``; a shorter stream is refused."""

    @abstractmethod
    def stat(self, ref: ImageRef) -> ImageStat:
        """Size and type; ``ImageNotFoundError`` when the object is absent."""

    @abstractmethod
    def delete(self, ref: ImageRef) -> None:
        """Remove the object; removing an absent one is not an error."""
