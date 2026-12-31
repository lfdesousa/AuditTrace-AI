"""The sources file read through the shared reader."""

from __future__ import annotations

from audittrace.services.image_store.sources.schema import ImageSourcesSchema
from audittrace.services.image_store.sources.source import ImageSource
from audittrace.services.runtime_config.reader import RuntimeConfigReader

IMAGE_SOURCES_KEY = "policy/image-sources/sources.json"
IMAGE_SOURCES_MAX_BYTES = 65536
#: The schemes this build serves.
KNOWN_SCHEMES = frozenset({"s3"})


def build_sources_reader(
    *, known_schemes: frozenset[str]
) -> RuntimeConfigReader[tuple[ImageSource, ...]]:
    """A reader of the sources file for the schemes given."""
    return RuntimeConfigReader(
        IMAGE_SOURCES_KEY,
        ImageSourcesSchema(known_schemes=known_schemes),
        max_bytes=IMAGE_SOURCES_MAX_BYTES,
        refresh_s=60,
        max_stale_s=300,
    )


READER = build_sources_reader(known_schemes=KNOWN_SCHEMES)
