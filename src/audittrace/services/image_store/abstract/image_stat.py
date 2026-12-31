"""What a store knows about an object without reading it."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ImageStat:
    """Size and type."""

    size: int
    content_type: str | None
