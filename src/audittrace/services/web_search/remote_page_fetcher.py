"""Asks the fetcher workload to read a page (``POST /internal/fetch {url, hosts}``).

The fetcher applies ALL the rules itself and answers the record, never the page. Only
``traceparent`` goes with the call (so the fetcher can log the caller's trace id); no
caller header, no session, no token. ``build_client`` is the ONE seam that constructs an HTTP
client for pages: the memory server (remote mode) and the fetcher app both obtain theirs here.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Collection
from typing import Any

import httpx
from opentelemetry.instrumentation.utils import suppress_http_instrumentation
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from audittrace.config import get_settings
from audittrace.services.web_search.errors import PAGE_FETCH_CODES
from audittrace.services.web_search.fetch_limits import FetchLimits
from audittrace.services.web_search.page_record import PageRecord
from audittrace.services.web_search.page_source import PageFetcher

FETCH_PATH = "/internal/fetch"
#: Slack on top of the page deadline for the hop to the fetcher itself.
_MARGIN_S = 2.0
_FIELDS = frozenset(f.name for f in dataclasses.fields(PageRecord))


def build_client() -> httpx.AsyncClient:
    """The ONE page client: never follows redirects; with ``web_search_fetcher_url`` set it
    is based on the fetcher workload."""
    base = get_settings().web_search_fetcher_url
    return httpx.AsyncClient(follow_redirects=False, base_url=base)


def _failed(detail: str) -> PageRecord:
    return PageRecord(fetch="fetch_error", detail=detail)


class RemotePageFetcher(PageFetcher):
    def __init__(self, client: httpx.AsyncClient, limits: FetchLimits) -> None:
        self._client = client
        self._limits = limits

    async def fetch(self, url: str, hosts: Collection[str]) -> PageRecord:
        carrier: dict[str, str] = {}
        TraceContextTextMapPropagator().inject(carrier)
        timeout_s = self._limits.page_timeout_s + _MARGIN_S
        try:
            async with asyncio.timeout(timeout_s):
                with suppress_http_instrumentation():
                    response = await self._client.post(
                        FETCH_PATH,
                        json={"url": url, "hosts": sorted(hosts)},
                        headers=carrier,
                        timeout=timeout_s,
                    )
        except (TimeoutError, httpx.TimeoutException):
            return PageRecord(fetch="timeout", detail="page deadline exceeded")
        except httpx.HTTPError as exc:
            return _failed(f"fetcher unreachable: {type(exc).__name__}")
        if response.status_code != 200:
            return _failed(f"fetcher answered status {response.status_code}")
        return self._record(response)

    @staticmethod
    def _record(response: httpx.Response) -> PageRecord:
        try:
            document: Any = response.json()
        except ValueError:
            return _failed("fetcher answered something that is not JSON")
        if (
            not isinstance(document, dict)
            or set(document) - _FIELDS
            or document.get("fetch") not in PAGE_FETCH_CODES
        ):
            return _failed("fetcher answered an unknown record")
        return PageRecord(**document)

    async def aclose(self) -> None:
        await self._client.aclose()
