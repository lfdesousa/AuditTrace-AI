"""The checks on a file's bytes. Nothing is decoded and no name is read."""

from __future__ import annotations

from audittrace.services.image_ingest.formats import MIME_OF_KIND, sniff

#: The bytes a kind is named from.
SNIFF_BYTES = 4096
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


def kind_code(kind: str, claim: str, accepted: tuple[str, ...]) -> str | None:
    """Why bytes of ``kind`` claimed as ``claim`` are refused, or None."""
    if kind not in MIME_OF_KIND:
        return _KIND_CODES.get(kind, "image_format_not_supported")
    if claim not in _NO_CLAIM and claim != MIME_OF_KIND[kind]:
        return "image_type_mismatch"
    return None if kind in accepted else "image_format_not_accepted"


def classify(
    head: bytes, claim: str, accepted: tuple[str, ...]
) -> tuple[str, str | None]:
    """The kind of the first bytes of a file and why it is refused, or None."""
    kind = sniff(head[:SNIFF_BYTES])
    return kind, kind_code(kind, claim, accepted)
