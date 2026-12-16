"""The paid search API: ``GET <api_url>?q=...`` with the key in an ``Authorization`` header,
never in a URL, a log line, a span or a row. Response shape (restated, not measured):
``{"web": {"results": [{"title", "url", "description"}]}}``."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from audittrace.services.web_search import provider_http
from audittrace.services.web_search.provider import SearchProvider
from audittrace.services.web_search.provider_answer import ProviderAnswer


class ApiSearchProvider(SearchProvider):
    name = "api"

    def __init__(self, url: str, key: str) -> None:
        self._url = url
        self._key = key
        self.host = urlsplit(url).hostname or ""

    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        max_results: int,
        language: str | None,
        timeout_s: float,
        engines: tuple[str, ...] | None = None,
    ) -> ProviderAnswer:
        params = {"q": query, "count": str(max_results)}
        if language:
            params["search_lang"] = language
        document = await provider_http.get_json(
            client,
            self._url,
            params=params,
            extra_headers={"Authorization": f"Bearer {self._key}"},
            timeout_s=timeout_s,
        )
        web = document.get("web")
        return ProviderAnswer(
            provider_http.cap_results(
                web.get("results") if isinstance(web, dict) else None,
                ("title", "url", "description"),
                max_results=max_results,
            )
        )
