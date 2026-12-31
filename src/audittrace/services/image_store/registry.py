"""Configured sources, found by name or by the location they own."""

from __future__ import annotations

from audittrace.services.image_store.abstract.errors import ImageStoreRefused
from audittrace.services.image_store.sources.source import ImageSource


class ImageStoreRegistry:
    """Keyed by source NAME: two sources of one scheme live side by side."""

    def __init__(self) -> None:
        self._sources: dict[str, ImageSource] = {}

    def add(self, source: ImageSource) -> ImageSource:
        if source.name in self._sources:
            raise ImageStoreRefused(f"source {source.name!r} is already registered")
        self._sources[source.name] = source
        return source

    def for_source(self, name: str) -> ImageSource:
        if name not in self._sources:
            raise ImageStoreRefused(f"no source named {name!r}")
        return self._sources[name]

    def for_uri(self, uri: str) -> ImageSource:
        """The one source whose scheme, bucket and prefix own ``uri``."""
        scheme, _, rest = uri.partition("://")
        bucket, _, key = rest.partition("/")
        if ".." not in key.split("/"):
            for source in self._sources.values():
                if (
                    source.scheme == scheme
                    and source.params.get("bucket") == bucket
                    and key.startswith(str(source.params.get("prefix", "")))
                ):
                    return source
        raise ImageStoreRefused("no configured source owns this location")
