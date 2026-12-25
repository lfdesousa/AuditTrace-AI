"""Reads a page in this process, through the shared lifespan client."""

from __future__ import annotations

from collections.abc import Collection

import httpx

from audittrace.services.web_search import page_fetcher
from audittrace.services.web_search.fetch_limits import FetchLimits
from audittrace.services.web_search.page_record import PageRecord
from audittrace.services.web_search.page_source import PageFetcher


class LocalPageFetcher(PageFetcher):
    def __init__(self, client: httpx.AsyncClient, limits: FetchLimits) -> None:
        self._client = client
        self._limits = limits

    async def fetch(self, url: str, hosts: Collection[str]) -> PageRecord:
        return await page_fetcher.fetch_page(self._client, url, hosts, self._limits)
