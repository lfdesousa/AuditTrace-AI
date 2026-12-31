"""The locator of a two-container (private, shared) family."""

from __future__ import annotations

from audittrace.services.image_store.abstract.errors import ImageStoreRefused
from audittrace.services.image_store.abstract.image_ref import ImageRef
from audittrace.services.image_store.abstract.layout import (
    CORPUS_KEY,
    PRIVATE_KEY,
    object_key,
)
from audittrace.services.image_store.abstract.source_locator import SourceLocator
from audittrace.services.image_store.abstract.source_not_supported_error import (
    SourceNotSupportedError,
)


class BucketLocator(SourceLocator):
    """The ADR-062 layout under a scheme of its own."""

    def __init__(self, scheme: str, private_bucket: str, shared_bucket: str) -> None:
        self._scheme = scheme
        self._private = private_bucket
        self._shared = shared_bucket

    @property
    def scheme(self) -> str:
        return self._scheme

    def locate(
        self,
        *,
        image_id: str,
        tier: str,
        owner: str,
        rendition: str,
        extension: str,
    ) -> ImageRef:
        if not owner:
            raise ImageStoreRefused("an image has an owner")
        key = object_key(
            image_id=image_id,
            tier=tier,
            owner=owner,
            rendition=rendition,
            extension=extension,
        )
        bucket = self._shared if tier == "corpus" else self._private
        return ImageRef(self._scheme, bucket, key)

    def parse(self, uri: str) -> ImageRef:
        scheme, sep, rest = uri.partition("://")
        if not sep or scheme != self._scheme:
            raise SourceNotSupportedError(scheme)
        bucket, _, key = rest.partition("/")
        owned = (bucket == self._shared and CORPUS_KEY.match(key)) or (
            bucket == self._private and PRIVATE_KEY.match(key)
        )
        if not owned:
            raise ImageStoreRefused("not an image location of this source")
        return ImageRef(scheme, bucket, key)

    def format(self, ref: ImageRef) -> str:
        return ref.uri
