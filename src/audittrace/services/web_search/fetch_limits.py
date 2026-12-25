"""The bounds of one page fetch, from the settings."""

from __future__ import annotations

from dataclasses import dataclass

from audittrace.config import Settings


@dataclass(frozen=True)
class FetchLimits:
    allow_http: bool
    max_bytes: int
    page_timeout_s: float
    excerpt_chars: int

    @classmethod
    def from_settings(cls, settings: Settings) -> FetchLimits:
        return cls(
            allow_http=settings.web_search_allow_http,
            max_bytes=settings.web_search_page_max_bytes,
            page_timeout_s=settings.web_search_page_timeout_s,
            excerpt_chars=settings.web_search_page_excerpt_chars,
        )
