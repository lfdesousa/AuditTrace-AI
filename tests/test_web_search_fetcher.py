"""B6 WEB-SEARCH-AUDITED ADDENDUM-1 -- the fetcher as its own process (RED at base).

Mesh ruling: page fetches run in a dedicated workload with its own service account.
``PageFetcher`` has two implementations behind one interface: ``LocalPageFetcher`` (in
process: tests and a deployment without a mesh) and ``RemotePageFetcher`` (HTTP to the
fetcher workload, chosen when ``AUDITTRACE_WEB_SEARCH_FETCHER_URL`` is set). The fetcher
app applies the SAME rules; it holds no database, no object store and no user token.
"""

from __future__ import annotations

import importlib
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests._web_search_rig import PAGE_HTML, PUBLIC_V4, post_search, sha256, world

FETCH = "/internal/fetch"


def fetcher_client() -> TestClient:
    return TestClient(importlib.import_module("audittrace.web_fetcher").app)


def test_the_fetcher_app_has_exactly_two_routes_and_no_user_surface() -> None:
    app = importlib.import_module("audittrace.web_fetcher").app
    assert sorted(
        (r.path, sorted(r.methods)) for r in app.routes if hasattr(r, "methods")
    ) == [("/health", ["GET"]), (FETCH, ["POST"])]


def test_the_fetcher_reads_a_public_page_and_returns_the_record_never_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with world(monkeypatch) as web, fetcher_client() as fetcher:
        response = fetcher.post(
            FETCH,
            json={"url": "http://pages.example/lavaux", "hosts": ["pages.example"]},
        )
        assert [r["host"] for r in web.page_requests()] == ["pages.example"]
    assert response.status_code == 200, response.text
    record = response.json()
    assert set(record) == {
        "final_url",
        "redirects",
        "status",
        "content_type",
        "bytes",
        "truncated",
        "sha256",
        "excerpt",
        "excerpt_chars",
        "excerpt_sha256",
        "fetch",
        "detail",
        "address",
    }
    assert (record["fetch"], record["sha256"], record["address"]) == (
        "fetched",
        sha256(PAGE_HTML),
        PUBLIC_V4,
    )
    assert len(record["excerpt"]) <= 4000 and "<p>" not in record["excerpt"]


@pytest.mark.parametrize(
    ("url", "hosts", "addresses", "code"),
    [
        ("http://pages.example/lavaux", ["other.example"], None, "refused_host"),
        ("http://pages.example/lavaux", [], None, "refused_host"),
        (
            "http://intranet.example/x",
            ["*"],
            {"intranet.example": ["10.0.0.9"]},
            "refused_address",
        ),
        ("http://169.254.169.254/latest/meta-data/", ["*"], None, "refused_address"),
        ("ftp://pages.example/lavaux", ["*"], None, "refused_scheme"),
    ],
)
def test_the_fetcher_applies_the_rules_itself(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    hosts: list[str],
    addresses: Any,
    code: str,
) -> None:
    with world(monkeypatch, addresses=addresses) as web, fetcher_client() as fetcher:
        response = fetcher.post(FETCH, json={"url": url, "hosts": hosts})
        assert web.page_requests() == [] and web.dialled == []
    assert (response.status_code, response.json()["fetch"]) == (200, code)


@pytest.mark.parametrize(
    "body",
    [
        {"url": "http://pages.example/lavaux"},
        {"hosts": ["*"]},
        {"url": 7, "hosts": ["*"]},
        {"url": "http://pages.example/lavaux", "hosts": ["*"], "headers": {"x": "y"}},
    ],
    ids=["no-hosts", "no-url", "url-not-a-string", "unknown-key"],
)
def test_a_malformed_fetch_request_is_exactly_422_and_contacts_nothing(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    with world(monkeypatch) as web, fetcher_client() as fetcher:
        assert fetcher.post(FETCH, json=body).status_code == 422
        assert web.requests == []


async def test_with_a_fetcher_url_the_memory_server_fetches_nothing_itself(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remote mode: the server's own shared client makes the provider call only; the page
    comes back from the fetcher app, with the same record as in local mode."""
    remote = importlib.import_module(
        "audittrace.services.web_search.remote_page_fetcher"
    )
    fetcher_app = importlib.import_module("audittrace.web_fetcher").app
    seen: list[dict[str, Any]] = []

    def build_client() -> httpx.AsyncClient:
        async def record(request: httpx.Request) -> None:
            seen.append({"url": str(request.url), "headers": dict(request.headers)})

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fetcher_app),
            base_url="http://audittrace-web-fetcher:8770",
            event_hooks={"request": [record]},
        )

    with world(
        monkeypatch, web_search_fetcher_url="http://audittrace-web-fetcher:8770"
    ) as web:
        monkeypatch.setattr(remote, "build_client", build_client)
        built: list[int] = []
        monkeypatch.setattr(
            remote, "build_client", lambda: (built.append(1), build_client())[1]
        )
        assert post_search(client).status_code == 200
        response = post_search(client)
        assert built == [1], "one client for the process, not one per search"
        page_request = web.page_requests()[-1]
    assert response.status_code == 200, response.text
    page = response.json()["pages"][0]
    assert (page["fetch"], page["sha256"], page["address"]) == (
        "fetched",
        sha256(PAGE_HTML),
        PUBLIC_V4,
    )
    assert {s["url"] for s in seen} == {
        "http://audittrace-web-fetcher:8770/internal/fetch"
    } and len(seen) == 2
    assert not {
        "authorization",
        "cookie",
        "x-session-id",
        "x-audittrace-message-id",
    } & set(seen[0]["headers"])
    assert page_request["headers"]["user-agent"].startswith("AuditTrace-WebSearch/")
