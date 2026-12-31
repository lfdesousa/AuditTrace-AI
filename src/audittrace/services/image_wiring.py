"""The one place that names the backend of the image pipeline."""

from __future__ import annotations

from typing import Any

from audittrace.config import Settings
from audittrace.services.image_ingest.staging_janitor import StagingJanitor
from audittrace.services.image_ingest.verdict_apply import ImageVerdictApplier
from audittrace.services.image_store.s3.s3_image_store_factory import (
    S3ImageStoreFactory,
)
from audittrace.services.image_store.s3.staged_objects import StagedObjects

#: The scanner's bound on both renditions together.
STAGED_MAX_BYTES = 50_000_000


def _staged(factory: S3ImageStoreFactory) -> StagedObjects:
    return StagedObjects(factory.provider, factory.shared_bucket)


def build_image_services(
    settings: Settings, session_factory: Any
) -> tuple[ImageVerdictApplier, StagingJanitor]:
    """The verdict applier and the staging janitor over this deployment's storage."""
    factory = S3ImageStoreFactory.from_settings()
    staged = _staged(factory)
    applier = ImageVerdictApplier(
        session_factory=session_factory,
        staged=staged,
        store_factory=factory,
        max_bytes=STAGED_MAX_BYTES,
    )
    janitor = StagingJanitor(
        session_factory=session_factory,
        staged=staged,
        grace_seconds=settings.image_ingest_staging_grace_seconds,
        interval_seconds=settings.scan_janitor_interval_seconds,
    )
    return applier, janitor
