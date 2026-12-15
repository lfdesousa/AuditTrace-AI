"""SearXNG: ``GET <url>/search?q=...&format=json``."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from audittrace.services.web_search import provider_http
from audittrace.services.web_search.provider import SearchProvider
from audittrace.services.web_search.search_result import SearchResult


class SearxngProvider(SearchProvider):
    name = "searxng"

    def __init__(self, url: str) -> None:
        self._url = url.rstrip("/")
        self.host = urlsplit(url).hostname or ""

    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        max_results: int,
        language: str | None,
        timeout_s: float,
    ) -> list[SearchResult]:
        params = {"q": query, "format": "json"}
        if language:
            params["language"] = language
        document = await provider_http.get_json(
            client, f"{self._url}/search", params=params, timeout_s=timeout_s
        )
        return provider_http.cap_results(
            document.get("results"),
            ("title", "url", "content"),
            max_results=max_results,
        )
