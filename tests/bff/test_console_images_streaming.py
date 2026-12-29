"""IR-1 console upload, ADDENDUM-1 B1: ``POST /console/images`` streams the body.

The BFF must never hold an upload whole: its memory may not depend on the size
of an upload. ``httpx.MockTransport`` reads the request before the handler sees
it, so it cannot tell a streamed body from a buffered one; these tests use a
transport that consumes the request stream itself.

Each test states what breaks it. No test here depends on the wall clock.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import tracemalloc
from collections.abc import Callable, Coroutine, Iterator
from typing import Any

import httpx
import pytest
from starlette.requests import ClientDisconnect

from bff.app import create_app, get_http_client
from bff.config import get_settings
from tests.bff.conftest import TEST_JWK, make_token
from tests.bff.test_console_files import (
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _minted_token_for,
    _settings,
)

CHUNK = bytes(range(256)) * 256  # 65536 bytes, one object reused for every piece
CONTENT_TYPE = "multipart/form-data; boundary=addendum1"


class _ConsumingUpstream(httpx.AsyncBaseTransport):
    """A memory server that reads the body piece by piece, as a real one does.

    ``delivered`` is how many pieces the CLIENT side had handed to the BFF; the
    transport notes that number at the moment its own first piece arrives.
    """

    def __init__(self, delivered: Callable[[], int]) -> None:
        self._delivered = delivered
        self.delivered_at_first_piece: int | None = None
        self.pieces = 0
        self.total = 0
        self.digest = hashlib.sha256()
        self.headers: httpx.Headers | None = None
        self.url: str | None = None
        self.completed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            await request.aread()
            return httpx.Response(200, json={"access_token": _minted_token_for("a")})
        assert url.startswith(ORCHESTRATOR_BASE), url
        self.url, self.headers = url, request.headers
        assert isinstance(request.stream, httpx.AsyncByteStream)
        async for piece in request.stream:
            if not piece:
                continue  # the framework ends its stream with an empty piece
            if self.delivered_at_first_piece is None:
                self.delivered_at_first_piece = self._delivered()
            self.pieces += 1
            self.total += len(piece)
            self.digest.update(piece)
        self.completed = True
        return httpx.Response(202, json={"items": []})


class _Call:
    """One ASGI request against the real app, its body delivered in pieces."""

    def __init__(
        self,
        pieces: int,
        *,
        declare_length: bool = True,
        disconnect_after: int | None = None,
    ) -> None:
        self.pieces = pieces
        self.delivered = 0
        self.disconnect_after = disconnect_after
        self.status: int | None = None
        self.body = b""
        self.upstream = _ConsumingUpstream(lambda: self.delivered)
        headers = [
            (b"authorization", f"Bearer {make_token(sub='a')}".encode()),
            (b"content-type", CONTENT_TYPE.encode()),
        ]
        if declare_length:
            headers.append((b"content-length", str(pieces * len(CHUNK)).encode()))
        self.scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/console/images",
            "raw_path": b"/console/images",
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
        }

    async def receive(self) -> dict[str, Any]:
        if (
            self.disconnect_after is not None
            and self.delivered >= self.disconnect_after
        ):
            return {"type": "http.disconnect"}
        if self.delivered >= self.pieces:
            return {"type": "http.disconnect"}
        self.delivered += 1
        return {
            "type": "http.request",
            "body": CHUNK,
            "more_body": self.delivered < self.pieces,
        }

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    async def run(self) -> None:
        app = create_app()
        app.dependency_overrides[get_settings] = lambda: _settings()
        async with httpx.AsyncClient(transport=self.upstream) as upstream:
            app.dependency_overrides[get_http_client] = lambda: upstream
            await app(self.scope, self.receive, self.send)


@contextlib.contextmanager
def _traced_growth() -> Iterator[Callable[[], int]]:
    """Python allocations traced for the block; the callable gives the peak growth so far."""
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base, _ = tracemalloc.get_traced_memory()
        yield lambda: tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()


def _run(make: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(make())


def test_the_memory_server_gets_its_first_piece_after_the_bff_took_one() -> None:
    """Breaks if the BFF reads the whole body before it forwards any of it.

    An identity, not a bound: a streaming BFF has taken exactly ONE piece from
    the client when the memory server sees its first; a buffering one has taken
    all of them.
    """
    call = _Call(pieces=64)
    _run(call.run)
    assert call.status == 202, call.body
    assert call.upstream.delivered_at_first_piece == 1
    assert call.upstream.pieces == 64


def test_the_bytes_and_the_declared_length_arrive_unchanged() -> None:
    """Breaks if a byte changes or the declared length is not passed on."""
    call = _Call(pieces=16)
    _run(call.run)
    assert call.status == 202, call.body
    assert call.upstream.url == f"{ORCHESTRATOR_BASE}/memory/images"
    assert call.upstream.total == 16 * len(CHUNK)
    assert call.upstream.digest.hexdigest() == hashlib.sha256(CHUNK * 16).hexdigest()
    assert call.upstream.headers is not None
    assert call.upstream.headers["content-length"] == str(16 * len(CHUNK))
    assert "transfer-encoding" not in call.upstream.headers
    assert call.upstream.headers["content-type"] == CONTENT_TYPE


def test_a_body_without_a_declared_length_goes_on_chunked() -> None:
    """Breaks if the BFF invents a length, or buffers to compute one."""
    call = _Call(pieces=16, declare_length=False)
    _run(call.run)
    assert call.status == 202, call.body
    assert call.upstream.headers is not None
    assert "content-length" not in call.upstream.headers
    assert call.upstream.headers["transfer-encoding"] == "chunked"
    assert call.upstream.digest.hexdigest() == hashlib.sha256(CHUNK * 16).hexdigest()
    assert call.upstream.delivered_at_first_piece == 1


def test_python_memory_does_not_grow_with_the_upload() -> None:
    """Breaks if any layer of the BFF joins the pieces into one body.

    32 MiB pass through; every piece is the SAME object, so only a copy made by
    the BFF can raise the traced peak. Joined once, the body alone is 32 MiB.
    The bound is an eighth of the body: a ratio, not a tuned figure.
    """
    pieces = 512
    size = pieces * len(CHUNK)
    call = _Call(pieces=pieces)
    with _traced_growth() as growth:
        _run(call.run)
        grew = growth()
    assert call.status == 202, call.body
    assert call.upstream.total == size
    assert grew < size // 8, f"traced peak grew by {grew} bytes"


def test_a_client_that_goes_away_mid_upload_is_not_answered_as_stored() -> None:
    """Breaks if a cut-off body is passed off as a complete upload."""
    call = _Call(pieces=64, disconnect_after=3)
    with pytest.raises(ClientDisconnect):
        _run(call.run)
    assert call.status != 202
    assert call.upstream.completed is False
    assert call.upstream.pieces == 3
