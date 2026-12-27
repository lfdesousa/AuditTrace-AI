"""The one key layout of image objects, shared by every family.

``private``: ``{owner}/images/{id}/{rendition}.{ext}`` in the private container (the
ADR-062 key function). ``corpus``: ``images/{id}/{rendition}.{ext}`` in the shared one.
"""

from __future__ import annotations

import re

from audittrace.services import memory_keys
from audittrace.services.image_store.abstract.errors import ImageStoreRefused
from audittrace.services.image_store.abstract.renditions import (
    EXTENSIONS,
    RENDITIONS,
    TIERS,
)

_ID = re.compile(r"^[A-Za-z0-9-]+$")
_TAIL = (
    r"images/[A-Za-z0-9-]+/(?:" + "|".join(RENDITIONS) + r")\."
    r"(?:" + "|".join(EXTENSIONS) + r")$"
)
CORPUS_KEY = re.compile("^" + _TAIL)
PRIVATE_KEY = re.compile(r"^[^/]+/" + _TAIL)


def object_key(
    *, image_id: str, tier: str, owner: str, rendition: str, extension: str
) -> str:
    """The bucket-relative key; every value is from a closed set or a plain id."""
    if tier not in TIERS or rendition not in RENDITIONS or extension not in EXTENSIONS:
        raise ImageStoreRefused("value outside the closed sets")
    if not _ID.match(image_id):
        raise ImageStoreRefused("image id is not a plain identifier")
    logical = f"images/{image_id}/{rendition}.{extension}"
    if tier == "corpus":
        return logical
    # An owner that cannot be a prefix raises the house error (403, never 500).
    return memory_keys.physical_key(owner, logical)
