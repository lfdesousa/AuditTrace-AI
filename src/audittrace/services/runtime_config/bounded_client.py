"""Object-store providers whose reads END: a socket timeout and no retry.

The shared providers keep their libraries' defaults (minio: 300 s per socket operation and
5 retries; boto3: 60 s and more attempts), which suit uploads and downloads. A read that
the caller will not wait for must also stop on its own, or its thread stays busy.
Only the client differs from the shared provider: same backend, settings and errors.
"""

from __future__ import annotations

import functools
import os

import boto3
import certifi
import urllib3
from audittrace_object_storage import ObjectStorageConfig, S3ObjectStorageProvider
from audittrace_object_storage.aws_backend import AWSObjectStorageProvider
from audittrace_object_storage.minio_backend import MinIOObjectStorageProvider
from botocore.config import Config
from minio import Minio


class _BoundedMinIO(MinIOObjectStorageProvider):
    def __init__(self, config: ObjectStorageConfig, timeout_s: float) -> None:
        assert config.endpoint and config.access_key and config.secret_key
        super().__init__(
            config.endpoint, config.access_key, config.secret_key, config.secure
        )
        # minio's own pool, but for the timeout and the retries
        self._client = Minio(
            config.endpoint,
            access_key=config.access_key,
            secret_key=config.secret_key,
            secure=config.secure,
            http_client=urllib3.PoolManager(
                timeout=urllib3.Timeout(connect=timeout_s, read=timeout_s),
                retries=False,
                cert_reqs="CERT_REQUIRED",
                ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
            ),
        )


class _BoundedS3(AWSObjectStorageProvider):
    def __init__(self, config: ObjectStorageConfig, timeout_s: float) -> None:
        assert config.region
        super().__init__(
            config.region,
            config.use_irsa,
            config.endpoint_url,
            config.access_key_id,
            config.secret_access_key,
        )
        keys = (
            {}
            if config.use_irsa
            else {
                "aws_access_key_id": config.access_key_id,
                "aws_secret_access_key": config.secret_access_key,
            }
        )
        self._client = boto3.client(
            "s3",
            region_name=config.region,
            endpoint_url=config.endpoint_url,
            config=Config(
                connect_timeout=timeout_s,
                read_timeout=timeout_s,
                retries={"total_max_attempts": 1},
            ),
            **keys,
        )


@functools.lru_cache(maxsize=1)
def bounded_provider(
    config: ObjectStorageConfig, timeout_s: float
) -> S3ObjectStorageProvider:
    """The provider of ``config`` with ``timeout_s`` per socket operation, kept until
    the timeout or the config changes."""
    if config.backend == "minio":
        return _BoundedMinIO(config, timeout_s)
    return _BoundedS3(config, timeout_s)
