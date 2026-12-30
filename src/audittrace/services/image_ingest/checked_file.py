"""One file of an intake, after the checks that need only its bytes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class CheckedFile:
    """``code`` is None while the file is acceptable."""

    index: int
    code: str | None
    kind: str | None = None
    sha256: str | None = None
    size: int = 0
    image_id: str | None = None
    status: str = "refused"
    #: Time spent on this file at intake.
    seconds: float = 0.0
    #: The staged write of an accepted file (``StagedFile``).
    staged: Any = None
