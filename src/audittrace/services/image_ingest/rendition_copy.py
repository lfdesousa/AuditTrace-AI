"""Moving the two staged renditions into the image store, proven by their hashes."""

from __future__ import annotations

import hashlib
import io
from typing import Any

from audittrace.services.image_ingest.staging_janitor import staged_keys

_EXTENSIONS = {"jpeg": "jpg", "png": "png", "webp": "webp"}
_CONTENT_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
_THUMBNAIL_EXTENSION = "jpg"


def copy_renditions(
    staged: Any,
    store_factory: Any,
    *,
    image_id: str,
    tier: str,
    owner: str,
    clean_format: str,
    sha256_clean: str,
    sha256_thumbnail: str,
    limit: int,
) -> tuple[str, int] | None:
    """Store both and answer ``(clean uri, clean bytes)``; None and nothing stored when
    a hash differs from the verdict's. Blocking: run off the loop."""
    if clean_format not in _EXTENSIONS:
        return None
    renditions = (
        ("clean", _EXTENSIONS[clean_format], sha256_clean),
        ("thumbnail", _THUMBNAIL_EXTENSION, sha256_thumbnail),
    )
    loaded = []
    for key, (rendition, extension, expected) in zip(
        staged_keys(image_id), renditions, strict=True
    ):
        data = staged.read(key, limit)
        if hashlib.sha256(data).hexdigest() != expected:
            return None
        loaded.append((rendition, extension, data))
    locator = store_factory.create_locator()
    store = store_factory.create_store()
    refs = []
    for rendition, extension, data in loaded:
        ref = locator.locate(
            image_id=image_id,
            tier=tier,
            owner=owner,
            rendition=rendition,
            extension=extension,
        )
        with io.BytesIO(data) as stream:
            store.write(
                ref,
                stream,
                length=len(data),
                content_type=_CONTENT_TYPES[extension],
            )
        refs.append(ref)
    return locator.format(refs[0]), len(loaded[0][2])


def delete_staged(staged: Any, image_id: str) -> None:
    """Remove the two staged names."""
    for key in staged_keys(image_id):
        staged.delete(key)
