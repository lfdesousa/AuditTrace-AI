"""Object-store providers whose reads END: a socket timeout and no retry.

The shared providers keep their libraries' defaults (minio: 300 s per socket operation and
5 retries; boto3: 60 s and more attempts), which suit uploads and downloads. A read that
the caller will not wait for must also stop on its own, or its thread stays busy.
Only the client differs from the shared provider: same backend, settings and errors.
"""

from __future__ import annotations

import functools

from audittrace_object_storage import ObjectStorageConfig, S3ObjectStorageProvider

from audittrace.services.runtime_config.bounded_minio import BoundedMinIOProvider
from audittrace.services.runtime_config.bounded_s3 import BoundedS3Provider


@functools.lru_cache(maxsize=1)
def bounded_provider(
    config: ObjectStorageConfig, timeout_s: float
) -> S3ObjectStorageProvider:
    """The provider of ``config`` with ``timeout_s`` per socket operation, kept until
    the timeout or the config changes."""
    if config.backend == "minio":
        return BoundedMinIOProvider(config, timeout_s)
    return BoundedS3Provider(config, timeout_s)
