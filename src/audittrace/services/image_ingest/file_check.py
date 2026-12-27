"""The checks on a file's bytes. Nothing is decoded and no name is read."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.formats import MIME_OF_KIND, sniff

_SNIFF_BYTES = 4096
#: A claimed type that says nothing.
_NO_CLAIM = frozenset({"", "application/octet-stream"})
_KIND_CODES: dict[str, str] = {
    "svg": "image_svg_not_supported",
    "psd": "image_format_not_supported",
    "zip": "image_archive_not_supported",
    "pdf": "image_pdf_use_documents",
    "heic": "image_heic_not_enabled",
    "postscript": "image_format_not_accepted",
}


def claimed_type(raw: str | None) -> str:
    """The media type of a claim, without its parameters."""
    return (raw or "").split(";")[0].strip().lower()


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def kind_code(kind: str, claim: str, accepted: tuple[str, ...]) -> str | None:
    """Why bytes of ``kind`` claimed as ``claim`` are refused, or None."""
    if kind not in MIME_OF_KIND:
        return _KIND_CODES.get(kind, "image_format_not_supported")
    if claim not in _NO_CLAIM and claim != MIME_OF_KIND[kind]:
        return "image_type_mismatch"
    return None if kind in accepted else "image_format_not_accepted"


async def check_file(
    upload: Any, index: int, *, accepted: tuple[str, ...], max_bytes: int
) -> CheckedFile:
    """Read at most ``max_bytes`` + 1, fingerprint and classify."""
    if (upload.size or 0) > max_bytes:
        return CheckedFile(index, "image_too_large", size=upload.size)
    content = await upload.read(max_bytes + 1)
    if not content:
        return CheckedFile(index, "image_empty")
    if len(content) > max_bytes:
        return CheckedFile(index, "image_too_large", size=len(content))
    kind = sniff(content[:_SNIFF_BYTES])
    claim = claimed_type(upload.content_type)
    return CheckedFile(
        index,
        kind_code(kind, claim, accepted),
        kind=kind,
        sha256=await asyncio.to_thread(_digest, content),
        size=len(content),
    )
