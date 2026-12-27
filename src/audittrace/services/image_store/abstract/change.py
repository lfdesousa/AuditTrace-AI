"""One change a source reports."""

from __future__ import annotations

from dataclasses import dataclass

from audittrace.services.image_store.abstract.image_ref import ImageRef


@dataclass(frozen=True, slots=True)
class Change:
    """``kind`` is ``added``, ``modified`` or ``deleted``."""

    ref: ImageRef
    kind: str
