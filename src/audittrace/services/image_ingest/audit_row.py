"""One ``interactions`` row per file at intake, per verdict, per janitor failure and
per refused request."""

from __future__ import annotations

import json
from typing import Any

from audittrace.routes.memory_scan import EVENT_CLASS_IMAGE_INGEST
from audittrace.services.image_ingest.failure_classes import FAILURE_CLASSES

_PROJECT = "default"
_SOURCE = "image_ingest"


def canonical(value: dict[str, Any] | None) -> str | None:
    """The stored form of a media document."""
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


async def write_row(
    user_id: str,
    *,
    question: str,
    failure_code: str | None,
    input_media: dict[str, Any] | None = None,
    output_media: dict[str, Any] | None = None,
) -> bool:
    """True when the row is stored. A class outside the closed set is a bug."""
    if failure_code is not None and failure_code not in FAILURE_CLASSES:
        raise ValueError(f"unknown image failure class: {failure_code!r}")
    from audittrace.routes.chat import _persist_interaction  # noqa: PLC0415

    stored = await _persist_interaction(
        _PROJECT,
        _SOURCE,
        question,
        "",
        0,
        0,
        None,
        "",
        user_id,
        status="failed" if failure_code else "success",
        failure_class=failure_code,
        event_class=EVENT_CLASS_IMAGE_INGEST,
        input_media=canonical(input_media),
        output_media=canonical(output_media),
    )
    return stored is not None
