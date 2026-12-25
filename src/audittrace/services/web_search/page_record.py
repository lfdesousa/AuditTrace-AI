"""One page, as the fetch path answers it (the same 13 fields in both processes)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class PageRecord:
    fetch: str
    detail: str | None = None
    final_url: str | None = None
    redirects: int = 0
    status: int | None = None
    content_type: str | None = None
    bytes: int = 0
    truncated: bool = False
    sha256: str | None = None
    excerpt: str = ""
    excerpt_chars: int = 0
    excerpt_sha256: str | None = None
    address: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)
