"""Image objects on the shared object-storage provider."""

from __future__ import annotations

import contextlib
import io
from collections.abc import Iterator
from typing import Any, BinaryIO

from audittrace_object_storage import ObjectNotFoundError

from audittrace.services.image_store.abstract.image_not_found_error import (
    ImageNotFoundError,
)
from audittrace.services.image_store.abstract.image_ref import ImageRef
from audittrace.services.image_store.abstract.image_stat import ImageStat
from audittrace.services.image_store.abstract.image_store import ImageStore


class S3ImageStore(ImageStore):
    """One provider; the reference names bucket and key."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    @contextlib.contextmanager
    def open_read(self, ref: ImageRef) -> Iterator[BinaryIO]:
        try:
            with self._provider.get_object(ref.bucket, ref.key) as reader:
                yield reader
        except ObjectNotFoundError as exc:
            raise ImageNotFoundError(ref.uri) from exc

    def write(
        self, ref: ImageRef, stream: BinaryIO, *, length: int, content_type: str
    ) -> None:
        data = stream.read(length)
        if len(data) != length:
            raise ValueError(f"short stream: {len(data)} of {length} bytes")
        with io.BytesIO(data) as buffer:
            self._provider.put_object(
                ref.bucket, ref.key, buffer, length, content_type=content_type
            )

    def stat(self, ref: ImageRef) -> ImageStat:
        try:
            found = self._provider.stat_object(ref.bucket, ref.key)
        except ObjectNotFoundError as exc:
            raise ImageNotFoundError(ref.uri) from exc
        return ImageStat(found.size, found.content_type)

    def delete(self, ref: ImageRef) -> None:
        with contextlib.suppress(ObjectNotFoundError):
            self._provider.remove_object(ref.bucket, ref.key)
