"""What one read of the object answers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class ConfigSnapshot[T]:
    """The result of one read.

    ``value`` is set only for ``valid``. ``sha256`` names the bytes read in full (None when
    none were: missing, unreadable, too large). ``served_from_cache`` is True only when the
    last store check failed and the last ``valid`` snapshot is served inside ``max_stale_s``.
    """

    outcome: str
    value: T | None
    sha256: str | None
    etag: str | None
    served_from_cache: bool = False
