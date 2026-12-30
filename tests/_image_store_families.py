"""IR-1 IMAGE-INGEST -- the storage families the contract suite runs against (not a test module).

A new connector proves conformance by adding ONE entry to ``FAMILIES`` and passing
``test_image_store_contract.py`` unchanged.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any, BinaryIO

from audittrace_object_storage import (
    ObjectMetadata,
    ObjectNotFoundError,
    ObjectReader,
    S3ObjectStorageProvider,
    StagedObject,
)

from tests.fakes.staged import MemoryStagedObject

PRIVATE_BUCKET = "memory-private"
SHARED_BUCKET = "memory-shared"


class DictProvider(S3ObjectStorageProvider):
    """A complete in-memory ``S3ObjectStorageProvider`` (the real ABC of audittrace-object-storage)."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str | None]] = {}
        self.open_readers = 0
        self.stats = 0
        self.reads = 0

    def list_objects(self, bucket: str, prefix: str = "") -> Iterator[ObjectMetadata]:
        for (b, key), (data, ctype) in sorted(self.objects.items()):
            if b == bucket and key.startswith(prefix):
                yield ObjectMetadata(
                    object_name=key, size=len(data), content_type=ctype
                )

    def get_object(self, bucket: str, key: str) -> ObjectReader:
        import io

        if (bucket, key) not in self.objects:
            raise ObjectNotFoundError(f"{bucket}/{key}")
        self.open_readers += 1
        self.reads += 1

        def closed() -> None:
            self.open_readers -= 1

        return ObjectReader(io.BytesIO(self.objects[(bucket, key)][0]), on_close=closed)

    def put_object(
        self,
        bucket: str,
        key: str,
        data: BinaryIO,
        length: int,
        content_type: str | None = None,
    ) -> None:
        self.objects[(bucket, key)] = (data.read(length), content_type)

    def staged_put(
        self, bucket: str, key: str, content_type: str | None = None
    ) -> StagedObject:
        def store(data: bytes) -> None:
            self.objects[(bucket, key)] = (data, content_type)

        return MemoryStagedObject(bucket, key, store)

    def stat_object(self, bucket: str, key: str) -> ObjectMetadata:
        if (bucket, key) not in self.objects:
            raise ObjectNotFoundError(f"{bucket}/{key}")
        data, ctype = self.objects[(bucket, key)]
        self.stats += 1
        etag = hashlib.sha256(data).hexdigest()[:32]
        return ObjectMetadata(
            object_name=key,
            size=len(data),
            etag=etag,
            content_type=ctype,
            last_modified=datetime.now(UTC),
        )

    def remove_object(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)

    def copy_object(
        self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str
    ) -> None:
        if (src_bucket, src_key) not in self.objects:
            raise ObjectNotFoundError(f"{src_bucket}/{src_key}")
        self.objects[(dst_bucket, dst_key)] = self.objects[(src_bucket, src_key)]

    def health_check(self) -> bool:
        return True


def _s3_family() -> Any:
    from audittrace.services.image_store.s3.s3_image_store_factory import (
        S3ImageStoreFactory,
    )

    return S3ImageStoreFactory(
        provider=DictProvider(),
        private_bucket=PRIVATE_BUCKET,
        shared_bucket=SHARED_BUCKET,
    )


def _memory_family() -> Any:
    from audittrace.services.image_store.memory.memory_image_store_factory import (
        MemoryImageStoreFactory,
    )

    return MemoryImageStoreFactory()


#: scheme -> a factory of a fresh, empty family
FAMILIES: dict[str, Callable[[], Any]] = {"s3": _s3_family, "memory": _memory_family}
