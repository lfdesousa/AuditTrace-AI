"""The S3 provider of a bounded read (see :mod:`.bounded_client`)."""

from __future__ import annotations

import boto3
from audittrace_object_storage import ObjectStorageConfig
from audittrace_object_storage.aws_backend import AWSObjectStorageProvider
from botocore.config import Config


class BoundedS3Provider(AWSObjectStorageProvider):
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
