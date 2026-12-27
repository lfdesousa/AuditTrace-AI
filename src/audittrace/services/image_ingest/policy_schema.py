"""The strict shape of the policy file."""

from __future__ import annotations

from typing import Any

from audittrace.services.image_ingest.formats import ACCEPTED_FORMATS_DEFAULT
from audittrace.services.image_ingest.policy_value import ImageIngestPolicy
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.schema import ConfigSchema

_KEYS = frozenset(
    {
        "version",
        "enabled",
        "accepted_formats",
        "keep_original",
        "corpus_max_items",
        "private_max_items_per_owner",
    }
)


def _fail(reason: str) -> None:
    raise SchemaError(reason)


def _cap(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        _fail("a cap is an integer of at least 1")
    return int(value)


class ImageIngestPolicySchema(ConfigSchema[ImageIngestPolicy]):
    """Every key required, no key more; ``heic`` is not in the decoder list."""

    def parse(self, document: Any) -> ImageIngestPolicy:
        if not isinstance(document, dict) or set(document) != _KEYS:
            _fail("the policy has exactly its six keys")
        if document["version"] != 1 or isinstance(document["version"], bool):
            _fail("version is 1")
        enabled, keep = document["enabled"], document["keep_original"]
        if not (isinstance(enabled, bool) and isinstance(keep, bool)):
            _fail("enabled and keep_original are booleans")
        formats = document["accepted_formats"]
        if (
            not isinstance(formats, list)
            or not formats
            or not all(f in ACCEPTED_FORMATS_DEFAULT for f in formats)
        ):
            _fail("accepted_formats is a non-empty subset of the decoder list")
        return ImageIngestPolicy(
            enabled=enabled,
            accepted_formats=tuple(formats),
            keep_original=keep,
            corpus_max_items=_cap(document["corpus_max_items"]),
            private_max_items_per_owner=_cap(document["private_max_items_per_owner"]),
        )
