"""The MinIO provider of a bounded read (see :mod:`.bounded_client`)."""

from __future__ import annotations

import os

import certifi
import urllib3
from audittrace_object_storage import ObjectStorageConfig
from audittrace_object_storage.minio_backend import MinIOObjectStorageProvider
from minio import Minio


class BoundedMinIOProvider(MinIOObjectStorageProvider):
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
