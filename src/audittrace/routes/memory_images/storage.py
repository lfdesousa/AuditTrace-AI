"""Where the intake stages the unscanned original (the quarantine prefix)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from functools import partial

from audittrace.config import get_settings
from audittrace.routes.memory import _get_minio_client
from audittrace.services.image_ingest.formats import MIME_OF_KIND
from audittrace.services.image_ingest.keys import image_quarantine_key
from audittrace.services.image_ingest.staged_file import StagedFile


def staged_originals(user_id: str) -> Callable[[str], StagedFile]:
    """``stage(kind)``: a new image id and the staged write of its original."""
    settings = get_settings()
    bucket = (
        settings.aws_bucket
        if settings.object_storage_backend == "aws"
        else settings.minio_shared_bucket
    )
    client = _get_minio_client()

    def stage(kind: str) -> StagedFile:
        image_id = str(uuid.uuid4())
        key = image_quarantine_key(user_id, image_id)
        return StagedFile(
            user_id=user_id,
            image_id=image_id,
            key=key,
            uri=f"s3://{bucket}/{key}",
            open_staged=partial(
                client.staged_put, bucket, key, content_type=MIME_OF_KIND[kind]
            ),
            remove_object=partial(client.remove_object, bucket, key),
        )

    return stage
