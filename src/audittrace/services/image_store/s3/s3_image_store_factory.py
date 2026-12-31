"""The S3 family: store, feed and locator over one provider and two buckets."""

from __future__ import annotations

from typing import Any

from audittrace.config import get_settings
from audittrace.services.image_store.abstract.bucket_locator import BucketLocator
from audittrace.services.image_store.abstract.change_feed import ChangeFeed
from audittrace.services.image_store.abstract.image_store import ImageStore
from audittrace.services.image_store.abstract.image_store_factory import (
    ImageStoreFactory,
)
from audittrace.services.image_store.abstract.source_locator import SourceLocator
from audittrace.services.image_store.abstract.upload_only_change_feed import (
    UploadOnlyChangeFeed,
)
from audittrace.services.image_store.s3.lazy_provider import LazyProvider
from audittrace.services.image_store.s3.s3_image_store import S3ImageStore


class S3ImageStoreFactory(ImageStoreFactory):
    """``s3://`` objects: private images in the private bucket, corpus in the shared one."""

    def __init__(
        self, *, provider: Any, private_bucket: str, shared_bucket: str
    ) -> None:
        self._provider = provider
        self._private = private_bucket
        self._shared = shared_bucket

    @classmethod
    def from_settings(cls) -> S3ImageStoreFactory:
        """The provider and buckets of this deployment."""
        from audittrace.dependencies import (  # noqa: PLC0415 - import cycle
            _create_object_storage_provider,
            container,
        )

        settings = get_settings()
        provider = container._instances.get("object_storage")
        if provider is None:
            provider = LazyProvider(lambda: _create_object_storage_provider(settings))
        aws = settings.object_storage_backend == "aws"
        return cls(
            provider=provider,
            private_bucket=(
                settings.aws_private_bucket if aws else settings.minio_private_bucket
            ),
            shared_bucket=(
                settings.aws_bucket if aws else settings.minio_shared_bucket
            ),
        )

    @property
    def provider(self) -> Any:
        """The object-storage provider of this family."""
        return self._provider

    @property
    def shared_bucket(self) -> str:
        """The bucket of corpus images and of the scanner's staged renditions."""
        return self._shared

    @property
    def scheme(self) -> str:
        return "s3"

    def create_store(self) -> ImageStore:
        return S3ImageStore(self._provider)

    def create_change_feed(self) -> ChangeFeed:
        return UploadOnlyChangeFeed()

    def create_locator(self) -> SourceLocator:
        return BucketLocator(self.scheme, self._private, self._shared)
