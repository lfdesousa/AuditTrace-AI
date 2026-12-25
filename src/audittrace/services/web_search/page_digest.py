"""What ``page_text.digest_page`` returns."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PageDigest:
    sha256: str
    excerpt: str
    excerpt_sha256: str
