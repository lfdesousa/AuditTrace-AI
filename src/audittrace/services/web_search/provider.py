"""The provider interface (spec section 10)."""

from __future__ import annotations

from abc import ABC, abstractmethod

import httpx

from audittrace.services.web_search.search_result import SearchResult


class SearchProvider(ABC):
    #: The name stored on the row and returned as ``provider`` (``searxng`` | ``api``).
    name: str
    #: The host NAME of the provider endpoint (never a path, a key or the query).
    host: str

    @abstractmethod
    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        max_results: int,
        language: str | None,
        timeout_s: float,
    ) -> list[SearchResult]:
        """Return at most ``max_results`` results, or raise ``WebSearchError``."""
