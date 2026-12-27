"""Where the intake puts the unscanned original (the quarantine prefix)."""

from __future__ import annotations

import io

from audittrace.config import get_settings
from audittrace.routes.memory import _get_minio_client


def put_original(key: str, content: bytes, content_type: str) -> str:
    """Store ``content`` under ``key`` in the shared bucket and answer its URI."""
    settings = get_settings()
    bucket = (
        settings.aws_bucket
        if settings.object_storage_backend == "aws"
        else settings.minio_shared_bucket
    )
    with io.BytesIO(content) as buffer:
        _get_minio_client().put_object(
            bucket, key, buffer, length=len(content), content_type=content_type
        )
    return f"s3://{bucket}/{key}"
