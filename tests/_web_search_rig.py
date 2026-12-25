"""B6 WEB-SEARCH-AUDITED -- shared rig of the web-search tests (not a test module).

* ``FakeWeb``: a REAL HTTP server on 127.0.0.1 that plays the search provider (SearXNG JSON
  at ``/search``, the generic API at ``/api``) AND the result pages, records every request,
  and can redirect, stream an endless body or answer any content type.
* The route refuses loopback, so page hosts are mapped in TWO named seams of the contract:
  ``resolver.resolve_host`` (name -> addresses; the guard then judges those addresses for
  real) and ``page_fetcher.dial_address`` (validated address -> socket address; identity in
  production). The guard itself is never patched.
* ``post_search``: the route through the REAL ``validate_jwt`` + ``require_user`` cold path.
* ADDENDUM-1: the read policy is a FILE in object storage, so ``hosts=`` no longer sets an
  env value: it installs a policy document through the two seams of the SHARED
  runtime-config store (``runtime_config.store.stat_object(key)`` -> ETag or None,
  ``read_object(key, max_bytes)`` -> bytes) and resets the policy's reader. ``policy=`` gives the raw bytes instead (``None`` = no object, an
  exception instance = a store error). The per-user rate limiter gets an in-memory Redis
  through its seam ``rate_limit.build_redis``.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from audittrace import config
from tests._evidence_rig import bearer, identity

USER = "00000000-0000-4000-8000-0000000000a1"
OTHER = "00000000-0000-4000-8000-0000000000b2"
SEARCH_SCOPE = "audittrace:web_search"
PATH = "/v1/web/search"
PUBLIC_V4 = "93.184.216.34"
QUERY = "programme culturel Lavaux septembre"
PAGE_HTML = (
    b"<html><head><title>Lavaux</title><script>var secret=1;</script></head>"
    b"<body><h1>Programme</h1><p>Visite des terrasses &amp; d\xc3\xa9gustation.</p></body></html>"
)

Answer = tuple[int, dict[str, str], bytes]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def policy_bytes(hosts: tuple[str, ...], read_pages: bool = True) -> bytes:
    return json.dumps(
        {"schema": 1, "read_pages": read_pages, "hosts": list(hosts)}
    ).encode()


class FakePolicyObject:
    """The policy object as the store seams see it; ``stats`` and ``reads`` count the calls."""

    def __init__(self, data: bytes | BaseException | None) -> None:
        self.data = data
        self.keys: list[str] = []
        self.stats = 0
        self.reads = 0

    def stat_object(self, key: str) -> str | None:
        self.keys.append(key)
        return self.stat_policy()

    def read_object(self, key: str, max_bytes: int) -> bytes:
        self.keys.append(key)
        return self.read_policy()[: max_bytes + 1]

    def stat_policy(self) -> str | None:
        self.stats += 1
        if isinstance(self.data, BaseException):
            raise self.data
        return None if self.data is None else f'"{sha256(self.data)[:32]}"'

    def read_policy(self) -> bytes:
        self.reads += 1
        if isinstance(self.data, BaseException):
            raise self.data
        assert self.data is not None
        return self.data


def results(*urls: str) -> list[dict[str, str]]:
    return [
        {"title": f"Result {i}", "url": url, "content": f"Snippet {i} about Lavaux."}
        for i, url in enumerate(urls, start=1)
    ]


class FakeWeb:
    """One loopback server for the provider and for every page host (routed by Host)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.provider_results: list[dict[str, str]] = []
        self.provider_answer: Callable[[], Answer] | None = None
        self.pages: dict[str, Callable[[], Answer]] = {}
        self.endless: set[str] = set()
        self.completed: dict[str, bool] = {}
        self.dialled: list[tuple[str, int]] = []
        self.policy = FakePolicyObject(None)
        self.redis: Any = None
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802 (stdlib hook name)
                split = urlsplit(self.path)
                host = (self.headers.get("host") or "").split(":")[0]
                key = f"{host}{split.path}"
                outer.requests.append(
                    {
                        "host": host,
                        "path": split.path,
                        "query": parse_qs(split.query),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                if split.path in ("/search", "/api"):
                    status, headers, body = (
                        outer.provider_answer()
                        if outer.provider_answer
                        else outer.provider_body(split.path)
                    )
                elif key in outer.endless:
                    self.send_response(200)
                    self.send_header("content-type", "text/html")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    outer.completed[key] = False
                    piece = b"<p>" + b"x" * 65_000 + b"</p>"
                    try:
                        for _ in range(1024):  # 64 MB: never fits a socket buffer
                            self.wfile.write(
                                f"{len(piece):x}\r\n".encode() + piece + b"\r\n"
                            )
                        self.wfile.write(b"0\r\n\r\n")
                        outer.completed[key] = True
                    except OSError:
                        pass
                    return
                elif key in outer.pages:
                    status, headers, body = outer.pages[key]()
                else:
                    status, headers, body = 404, {"content-type": "text/plain"}, b"no"
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def provider_body(self, path: str) -> Answer:
        if path == "/api":
            doc: dict[str, Any] = {
                "web": {
                    "results": [
                        {
                            "title": r["title"],
                            "url": r["url"],
                            "description": r["content"],
                        }
                        for r in self.provider_results
                    ]
                }
            }
        else:
            doc = {"results": self.provider_results}
        return 200, {"content-type": "application/json"}, json.dumps(doc).encode()

    def page(
        self,
        host_path: str,
        body: bytes = PAGE_HTML,
        ctype: str = "text/html; charset=utf-8",
        status: int = 200,
        **headers: str,
    ) -> None:
        self.pages[host_path] = lambda: (
            status,
            {"content-type": ctype, **headers},
            body,
        )

    def page_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] not in ("/search", "/api")]

    def __enter__(self) -> FakeWeb:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@contextmanager
def search_env(
    monkeypatch: Any,
    web: FakeWeb | None = None,
    *,
    provider: str = "searxng",
    hosts: tuple[str, ...] = ("pages.example",),
    addresses: dict[str, list[str]] | None = None,
    policy: Any = ...,
    **env: str,
) -> Iterator[None]:
    """The settings of one test plus the two seams. ``addresses`` maps a page host to what
    DNS answers (default: one public address); the dial seam sends every validated address
    to the loopback fake."""
    if web is not None:
        monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_PROVIDER", provider)
        monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_SEARXNG_URL", web.base_url)
        monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_API_URL", f"{web.base_url}/api")
        monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_API_KEY", "provider-key-b6")
        web.policy = FakePolicyObject(policy_bytes(hosts) if policy is ... else policy)
        monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_ALLOW_HTTP", "true")
        table = addresses or {}

        async def resolve_host(host: str, port: int) -> list[str]:
            return table.get(host, [PUBLIC_V4])

        def dial_address(address: str, port: int) -> tuple[str, int]:
            web.dialled.append((address, port))
            return "127.0.0.1", web.port

        resolver = importlib.import_module("audittrace.services.web_search.resolver")
        fetcher = importlib.import_module("audittrace.services.web_search.page_fetcher")
        monkeypatch.setattr(resolver, "resolve_host", resolve_host)
        monkeypatch.setattr(fetcher, "dial_address", dial_address)
        store = importlib.import_module("audittrace.services.runtime_config.store")
        policy_module = importlib.import_module("audittrace.services.web_search.policy")
        limiter = importlib.import_module("audittrace.services.web_search.rate_limit")
        monkeypatch.setattr(store, "stat_object", web.policy.stat_object)
        monkeypatch.setattr(store, "read_object", web.policy.read_object)
        policy_module.READER.reset()
        import fakeredis

        web.redis = fakeredis.FakeAsyncRedis()
        monkeypatch.setattr(limiter, "build_redis", lambda: web.redis)
    for name, value in env.items():
        monkeypatch.setenv(f"AUDITTRACE_{name.upper()}", value)
    config.get_settings.cache_clear()
    try:
        yield
    finally:
        config.get_settings.cache_clear()


def post_search(
    client: Any,
    body: Any = None,
    *,
    sub: str = USER,
    scope: str = SEARCH_SCOPE,
    headers: dict[str, str] | None = None,
    token: bool = True,
) -> Any:
    payload = {"query": QUERY} if body is None else body
    if not token:
        return client.post(PATH, json=payload, headers=headers or {})
    with identity(sub, scope):
        return client.post(
            PATH, json=payload, headers={**bearer(sub), **(headers or {})}
        )


def error_of(response: Any) -> dict[str, Any]:
    error: dict[str, Any] = response.json()["error"]
    return error


@contextmanager
def world(monkeypatch: Any, *urls: str, **kw: Any) -> Iterator[FakeWeb]:
    """A provider that answers ``urls`` (default: one allowed page) and the env around it.
    Used INSIDE the test body, so a missing module is a FAILED test, not a setup error."""
    with FakeWeb() as web:
        web.provider_results = results(*(urls or ("http://pages.example/lavaux",)))
        web.page("pages.example/lavaux")
        with search_env(monkeypatch, web, **kw):
            yield web
