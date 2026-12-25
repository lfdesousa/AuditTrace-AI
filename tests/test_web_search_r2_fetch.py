"""B6 WEB-SEARCH-AUDITED S1 round 2, F4: a result URL the HTTP client cannot even build a
request for (a control character) is ONE failed page (``fetch_error``), never a failed call.
``fetch_page`` documents that it never raises for a page problem.

Falsifiability: drop ``httpx.InvalidURL`` from the handled errors of ``fetch_page`` and both
tests go RED (the exception escapes the page, and through ``read_pages`` the whole call).
"""

from __future__ import annotations

import time

import httpx
import pytest

from audittrace.services.web_search import page_fetcher, pages, resolver
from audittrace.services.web_search.fetch_limits import FetchLimits
from audittrace.services.web_search.local_page_fetcher import LocalPageFetcher
from audittrace.services.web_search.read_policy import ReadPolicy
from audittrace.services.web_search.search_result import SearchResult

LIMITS = FetchLimits(
    allow_http=False, max_bytes=1000, page_timeout_s=1.0, excerpt_chars=50
)
BAD_URLS = ["https://example.org/a\x7fb", "https://example.org/a\x00b"]


def _client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/plain"}, content=b"ok"
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _public_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve_host(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(resolver, "resolve_host", resolve_host)


@pytest.mark.parametrize("url", BAD_URLS)
async def test_a_url_with_a_control_character_is_a_fetch_error_not_an_exception(
    url: str,
) -> None:
    async with _client() as client:
        record = await page_fetcher.fetch_page(client, url, ("*",), LIMITS)
    assert record.fetch == "fetch_error"
    assert record.detail == "transport failure: InvalidURL"


async def test_one_such_result_does_not_fail_the_pages_read_beside_it() -> None:
    results = [
        SearchResult(title="t", url=BAD_URLS[0], snippet="s"),
        SearchResult(title="t", url="https://example.org/fine", snippet="s"),
    ]
    policy = ReadPolicy(outcome="all", hosts=(), sha256=None, etag=None)
    async with _client() as client:
        records = await pages.read_pages(
            LocalPageFetcher(client, LIMITS),
            results,
            policy,
            count=2,
            deadline=time.monotonic() + 5,
        )
    assert [r.fetch for r in records] == ["fetch_error", "fetched"]
