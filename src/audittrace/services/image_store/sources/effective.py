"""What the service actually serves, given what the reader answered."""

from __future__ import annotations

from typing import Any

from audittrace.services.image_store.sources.schema import BUILTIN_NAME
from audittrace.services.image_store.sources.source import ImageSource
from audittrace.services.runtime_config import outcomes
from audittrace.services.runtime_config.snapshot import ConfigSnapshot

BUILTIN = ImageSource(BUILTIN_NAME, "s3", True, {"prefix": "images/"}, "")


def effective_sources(
    snapshot: ConfigSnapshot[tuple[ImageSource, ...]],
) -> tuple[ImageSource, ...]:
    """The builtin source, then the enabled ones of a valid file."""
    if snapshot.outcome != outcomes.VALID or snapshot.value is None:
        return (BUILTIN,)
    return (BUILTIN, *(s for s in snapshot.value if s.enabled))


def row_fields(
    snapshot: ConfigSnapshot[Any], source_name: str
) -> dict[str, str | bool | None]:
    """What a manifest row records about the file that was in force."""
    return {
        "source_name": source_name,
        "sources_outcome": snapshot.outcome,
        "sources_sha256": snapshot.sha256,
        "sources_etag": snapshot.etag,
        "sources_served_from_cache": snapshot.served_from_cache,
    }
