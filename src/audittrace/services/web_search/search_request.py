"""The validated body of ``POST /v1/web/search``."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SearchRequest:
    query: str
    max_results: int = 5
    fetch_pages: int = 3
    language: str | None = None
