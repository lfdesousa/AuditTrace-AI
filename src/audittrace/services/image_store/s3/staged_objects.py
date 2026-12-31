"""The staged renditions the scanner wrote. Nothing outside the staging prefix."""

from __future__ import annotations

import contextlib
from typing import Any

from audittrace_object_storage import ObjectNotFoundError

from audittrace.services.image_store.abstract.errors import ImageStoreRefused
from audittrace.services.image_store.abstract.image_not_found_error import (
    ImageNotFoundError,
)


class StagedObjects:
    """Read and delete under ``images-staging/`` of one bucket."""

    PREFIX = "images-staging/"

    def __init__(self, provider: Any, bucket: str) -> None:
        self._provider = provider
        self._bucket = bucket

    def _check(self, key: str) -> None:
        if not key.startswith(self.PREFIX) or ".." in key.split("/"):
            raise ImageStoreRefused("only staged objects may be touched here")

    def read(self, key: str, limit: int) -> bytes:
        """At most ``limit`` bytes; more is refused, never truncated."""
        self._check(key)
        try:
            with self._provider.get_object(self._bucket, key) as reader:
                data = reader.read(limit + 1)
        except ObjectNotFoundError as exc:
            raise ImageNotFoundError(key) from exc
        if len(data) > limit:
            raise ImageStoreRefused("staged object over the size bound")
        return bytes(data)

    def delete(self, key: str) -> None:
        self._check(key)
        with contextlib.suppress(ObjectNotFoundError):
            self._provider.remove_object(self._bucket, key)
