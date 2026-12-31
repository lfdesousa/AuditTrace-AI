"""Image objects in a dictionary."""

from __future__ import annotations

import contextlib
import io
from collections.abc import Iterator
from typing import BinaryIO

from audittrace.services.image_store.abstract.image_not_found_error import (
    ImageNotFoundError,
)
from audittrace.services.image_store.abstract.image_ref import ImageRef
from audittrace.services.image_store.abstract.image_stat import ImageStat
from audittrace.services.image_store.abstract.image_store import ImageStore


class MemoryImageStore(ImageStore):
    """The objects are held by the factory, so every store of a family sees them."""

    def __init__(self, objects: dict[str, tuple[bytes, str]]) -> None:
        self._objects = objects

    def _get(self, ref: ImageRef) -> tuple[bytes, str]:
        if ref.uri not in self._objects:
            raise ImageNotFoundError(ref.uri)
        return self._objects[ref.uri]

    @contextlib.contextmanager
    def open_read(self, ref: ImageRef) -> Iterator[BinaryIO]:
        data, _ = self._get(ref)
        with io.BytesIO(data) as reader:
            yield reader

    def write(
        self, ref: ImageRef, stream: BinaryIO, *, length: int, content_type: str
    ) -> None:
        data = stream.read(length)
        if len(data) != length:
            raise ValueError(f"short stream: {len(data)} of {length} bytes")
        self._objects[ref.uri] = (data, content_type)

    def stat(self, ref: ImageRef) -> ImageStat:
        data, content_type = self._get(ref)
        return ImageStat(len(data), content_type)

    def delete(self, ref: ImageRef) -> None:
        self._objects.pop(ref.uri, None)
