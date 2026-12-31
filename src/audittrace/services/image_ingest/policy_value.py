"""The parsed policy document."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ImageIngestPolicy:
    """The switches the operator turns per deployment."""

    enabled: bool
    accepted_formats: tuple[str, ...]
    keep_original: bool
    corpus_max_items: int
    private_max_items_per_owner: int
