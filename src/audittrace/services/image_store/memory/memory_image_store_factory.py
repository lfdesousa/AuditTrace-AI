"""The in-process family."""

from __future__ import annotations

from audittrace.services.image_store.abstract.bucket_locator import BucketLocator
from audittrace.services.image_store.abstract.change_feed import ChangeFeed
from audittrace.services.image_store.abstract.image_store import ImageStore
from audittrace.services.image_store.abstract.image_store_factory import (
    ImageStoreFactory,
)
from audittrace.services.image_store.abstract.source_locator import SourceLocator
from audittrace.services.image_store.abstract.upload_only_change_feed import (
    UploadOnlyChangeFeed,
)
from audittrace.services.image_store.memory.memory_image_store import MemoryImageStore


class MemoryImageStoreFactory(ImageStoreFactory):
    """``memory://`` objects, private to this factory instance."""

    def __init__(self) -> None:
        self._objects: dict[str, tuple[bytes, str]] = {}

    @property
    def scheme(self) -> str:
        return "memory"

    def create_store(self) -> ImageStore:
        return MemoryImageStore(self._objects)

    def create_change_feed(self) -> ChangeFeed:
        return UploadOnlyChangeFeed()

    def create_locator(self) -> SourceLocator:
        return BucketLocator(self.scheme, "private", "shared")
