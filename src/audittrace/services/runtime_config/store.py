"""The object-store seams of the runtime-config reader.

Three module-level functions, each a seam the tests replace: ``stat_object`` (the ETag, or
None when the object does not exist), ``read_object`` (the bytes, bounded) and
``write_object`` (the operator write path only; the reader never calls it). They use the
server's own object-storage provider and the SHARED bucket.

Inside :func:`bounded` the reads use a client that gives up: see
:mod:`.bounded_client`. The value travels with the context, so also into the worker thread
of ``asyncio.to_thread``.
"""

from __future__ import annotations

import contextlib
import contextvars
import io
from collections.abc import Iterator
from typing import Any

from audittrace_object_storage import ObjectNotFoundError

from audittrace.config import get_settings

_TIMEOUT_S: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "runtime_config_store_timeout_s", default=None
)


@contextlib.contextmanager
def bounded(timeout_s: float) -> Iterator[None]:
    """Store operations of this context give up after ``timeout_s`` of silence, without
    a retry."""
    with contextlib.ExitStack() as stack:
        stack.callback(_TIMEOUT_S.reset, _TIMEOUT_S.set(timeout_s))
        yield


def _bounded_provider(timeout_s: float) -> Any:
    from audittrace.dependencies import object_storage_config
    from audittrace.services.runtime_config.bounded_client import bounded_provider

    return bounded_provider(object_storage_config(get_settings()), timeout_s)


def _provider() -> Any:
    from audittrace.dependencies import _create_object_storage_provider, container

    timeout_s = _TIMEOUT_S.get()
    if timeout_s is not None:
        return _bounded_provider(timeout_s)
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
