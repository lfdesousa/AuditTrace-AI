"""The plain-language text of each refusal code."""

from __future__ import annotations

_MESSAGES: dict[str, str] = {
    "image_empty": "The file is empty.",
    "image_too_large": "The file is larger than the limit: export a smaller image.",
    "image_type_mismatch": "The content does not match the declared type.",
    "image_format_not_supported": "This file format is not supported.",
    "image_svg_not_supported": "SVG files are not supported: export to PNG.",
    "image_archive_not_supported": "Archives are not supported: upload the images.",
    "image_pdf_use_documents": "PDF files are not supported here: use the documents.",
    "image_heic_not_enabled": "HEIC files are not supported: export to JPEG.",
    "image_format_not_accepted": "This format is not supported by this deployment.",
    "image_too_many_pixels": (
        "The image has more than {max_pixels} pixels: export at 150 dpi or smaller, "
        "then upload it again."
    ),
    "image_decode_failed": "The image could not be read.",
    "image_decode_timeout": "The image took too long to read.",
    "image_pipeline_unavailable": "The image pipeline is not available. Try again later.",
    "image_limit_reached": (
        "The image library holds its maximum of {max_items} images: "
        "ask the administrator to raise the limit."
    ),
}


def message_for(code: str, **params: int) -> str:
    """The text of ``code``; an unknown code is a programming error."""
    if code not in _MESSAGES:
        raise ValueError(f"unknown image refusal code: {code!r}")
    return _MESSAGES[code].format(**params)
