"""The two closed sets of refusal codes."""

from __future__ import annotations

ITEM_CODES: frozenset[str] = frozenset(
    {
        "image_empty",
        "image_too_large",
        "image_type_mismatch",
        "image_format_not_supported",
        "image_svg_not_supported",
        "image_archive_not_supported",
        "image_pdf_use_documents",
        "image_heic_not_enabled",
        "image_format_not_accepted",
        "image_too_many_pixels",
        "image_decode_failed",
        "image_decode_timeout",
        "image_pipeline_unavailable",
        "image_limit_reached",
    }
)

REQUEST_CODES: frozenset[str] = frozenset(
    {
        "image_request_too_large",
        "image_too_many_files",
        "image_ingest_disabled",
        "image_pipeline_unavailable",
    }
)
