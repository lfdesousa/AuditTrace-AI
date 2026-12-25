"""The object-store seams of the runtime-config reader.

Three module-level functions, each a seam the tests replace: ``stat_object`` (the ETag, or
None when the object does not exist), ``read_object`` (the bytes, bounded) and
``write_object`` (the operator write path only; the reader never calls it). They use the
server's own object-storage provider and the SHARED bucket.
"""

from __future__ import annotations

import io
from typing import Any

from audittrace_object_storage import ObjectNotFoundError

from audittrace.config import get_settings


def _provider() -> Any:
    from audittrace.dependencies import _create_object_storage_provider, container

    cached = container._instances.get("object_storage")
    if cached is not None:
        return cached
    return _create_object_storage_provider(get_settings())


def _bucket() -> str:
    settings = get_settings()
    return (
        settings.aws_bucket
        if settings.object_storage_backend == "aws"
        else settings.minio_shared_bucket
    )


def stat_object(key: str) -> str | None:
    """The object's ETag, or None when it does not exist. Blocking: call through a thread."""
    try:
        etag: str | None = _provider().stat_object(_bucket(), key).etag
    except ObjectNotFoundError:
        return None
    return etag or ""


def read_object(key: str, max_bytes: int) -> bytes:
    """At most ``max_bytes + 1`` bytes of the object, so a caller can tell "too large" from
    "exactly full" without reading the whole object. Blocking: call through a thread."""
    with _provider().get_object(_bucket(), key) as response:
        data: bytes = response.read(max_bytes + 1)
    return data


def write_object(key: str, data: bytes) -> str:
    """Write ``data`` and return the new ETag. Blocking: call through a thread."""
    provider = _provider()
    provider.put_object(
        _bucket(),
        key,
        io.BytesIO(data),
        length=len(data),
        content_type="application/json",
    )
    etag: str | None = provider.stat_object(_bucket(), key).etag
    return etag or ""
