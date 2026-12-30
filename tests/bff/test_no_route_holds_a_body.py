"""IR-1 ADDENDUM-4 as amended by ADDENDUM-5: no BFF route holds a request body whole.

ADDENDUM-5: every limit is set through ``bff.request_limits`` (the runtime policy), never
through the environment; the per-user tests moved to ``test_request_limits_bff.py``.

Thirteen handlers read their body with ``await request.body()`` before they
forwarded it, so three bodies at the general ceiling passed the container's
memory limit. Every handler now forwards the pieces as they arrive.

``httpx.MockTransport`` reads the request before the handler sees it, so it
cannot tell a streamed body from a buffered one; these tests use a transport
that consumes the request stream itself. The token checks are replaced: the
subject here is the body, and the auth tests of each route stay as they are.

Each test states what breaks it. No test here depends on the wall clock.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import hashlib
import logging
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import ClientDisconnect

import bff
import bff.app as app_module
from audittrace.services.memory_write_limit import request_body_ceiling
from bff import image_uploads, request_limits
from bff.app import create_app, get_http_client
from bff.body_limit_middleware import BodyLimitMiddleware
from bff.chat_scopes import CHAT_SCOPE_STRING
from bff.config import Settings, get_settings
from bff.upstream_gate import GatedTransport

ORCHESTRATOR_BASE = "http://memory-server.test"
CHUNK = bytes(range(256)) * 256  # 65536 bytes, one object reused for every piece
CONTENT_TYPE = "application/json"

# One row per handler that read its body whole at c03730d2 (CODE-INDEX,
# ``calls request.body``, 13 rows under bff/), plus the one that already streamed.
HANDLERS: dict[str, tuple[str, str]] = {
    "chat_completions": ("POST", "/v1/chat/completions"),
    "images_generations": ("POST", "/v1/images/generations"),
    "web_search": ("POST", "/v1/web/search"),
    "memory_proxy": ("POST", "/memory/upload"),
    "console_files": ("POST", "/console/files"),
    "console_conversations": ("POST", "/console/conversations"),
    "console_presets": ("POST", "/console/presets"),
    "console_prompts": ("POST", "/console/prompts"),
    "console_chat_projects": ("POST", "/console/chat-projects"),
    "console_file_records": ("POST", "/console/file-records"),
    "console_agents": ("POST", "/console/agents"),
    "console_conversation_tags": ("POST", "/console/conversation-tags"),
    "console_tool_favorites": ("POST", "/console/tool-favorites"),
}
ALREADY_STREAMED = {"console_images": ("POST", "/console/images")}
ONE_PER_CLASS = ("chat_completions", "memory_proxy", "console_conversations")


def _limits(monkeypatch: pytest.MonkeyPatch, **fields: int) -> None:
    """Put other limits in force for one test, the way a policy change does."""
    monkeypatch.setattr(
        request_limits,
        "_current",
        dataclasses.replace(request_limits.current(), **fields),
    )


def _settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        exchange_client_secret="s3cr3t",
        orchestrator_base_url=ORCHESTRATOR_BASE,
    )


class _ConsumingUpstream(httpx.AsyncBaseTransport):
    """A memory server that reads the body piece by piece, as a real one does."""

    def __init__(self, delivered: Callable[[], int]) -> None:
        self._delivered = delivered
        self.delivered_at_first_piece: int | None = None
        self.pieces = 0
        self.total = 0
        self.digest = hashlib.sha256()
        self.headers: httpx.Headers | None = None
        self.completed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert url.startswith(ORCHESTRATOR_BASE), url
        if "/refusals" in url:  # the best-effort refusal record of the chat routes
            await request.aread()
            return httpx.Response(204)
        self.headers = request.headers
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
        return httpx.Response(202, json={"ok": True})


class _Call:
    """One ASGI request against the real app, its body delivered in pieces."""

    def __init__(
        self,
        handler: str,
        pieces: int,
        *,
        method: str | None = None,
        path: str | None = None,
        declared: str | None = "auto",
        chunked: bool = False,
        disconnect_after: int | None = None,
        stall_after: int | None = None,
    ) -> None:
        verb, route = {**HANDLERS, **ALREADY_STREAMED}[handler]
        self.stall_after = stall_after
        self.pieces = pieces
        self.delivered = 0
        self.ended = False
        self.disconnect_after = disconnect_after
        self.status: int | None = None
        self.body = b""
        self.upstream = _ConsumingUpstream(lambda: self.delivered)
        headers = [
            (b"authorization", b"Bearer not-inspected"),
            (b"content-type", CONTENT_TYPE.encode()),
        ]
        if chunked:
            headers.append((b"transfer-encoding", b"chunked"))
        elif declared == "auto":
            headers.append((b"content-length", str(pieces * len(CHUNK)).encode()))
        elif declared is not None:
            headers.append((b"content-length", declared.encode()))
        target = path or route
        self.scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method or verb,
            "scheme": "http",
            "path": target,
            "raw_path": target.encode(),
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
        if self.stall_after is not None and self.delivered >= self.stall_after:
            await asyncio.Event().wait()  # the caller is silent, for ever
        if self.ended:
            return {"type": "http.disconnect"}
        if self.pieces == 0:
            self.ended = True
            return {"type": "http.request", "body": b"", "more_body": False}
        self.delivered += 1
        self.ended = self.delivered >= self.pieces
        return {"type": "http.request", "body": CHUNK, "more_body": not self.ended}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    async def run(self) -> None:
        app = create_app()
        app.dependency_overrides[get_settings] = _settings
        async with httpx.AsyncClient(transport=self.upstream) as upstream:
            app.dependency_overrides[get_http_client] = lambda: upstream
            await app(self.scope, self.receive, self.send)


@pytest.fixture(autouse=True)
def _identity_is_not_the_subject(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def claims(*_args: object, **_kwargs: object) -> dict[str, str]:
        return {
            "sub": "a",
            "scope": CHAT_SCOPE_STRING + " audittrace:web_search audittrace:images",
        }

    async def minted(*_args: object, **_kwargs: object) -> str:
        return "minted"

    monkeypatch.setattr(app_module, "validate_inbound_token", claims)
    monkeypatch.setattr(app_module, "exchange_token", minted)
    get_settings.cache_clear()
    request_limits.reset_for_tests()
    image_uploads.reset_for_tests()
    yield
    get_settings.cache_clear()
    request_limits.reset_for_tests()
    image_uploads.reset_for_tests()


@contextlib.contextmanager
def _traced_growth() -> Iterator[Callable[[], int]]:
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base, _ = tracemalloc.get_traced_memory()
        yield lambda: tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()


def test_no_module_of_the_bff_reads_a_request_body_whole() -> None:
    """Breaks if any BFF module calls ``.body()``, ``.json()`` or ``.form()`` on a request.

    An equality with the empty set, read from the source with ``ast``: a new
    route cannot bring the whole-body read back unnoticed.
    """
    found = set()
    for source in sorted(Path(bff.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(source.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"body", "json", "form"}
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "request"
            ):
                found.add(f"{source.name}:{node.lineno}")
    assert found == set()


@pytest.mark.parametrize("handler", sorted(HANDLERS))
def test_the_memory_server_gets_its_first_piece_after_the_bff_took_one(
    handler: str,
) -> None:
    """Breaks if this handler reads the whole body before it forwards any of it.

    An identity, not a bound: a streaming BFF has taken exactly ONE piece from
    the client when the memory server sees its first; a buffering one has taken
    all of them.
    """
    call = _Call(handler, pieces=48)
    asyncio.run(call.run())
    assert call.status == 202, call.body
    assert call.upstream.delivered_at_first_piece == 1
    assert call.upstream.pieces == 48
    assert call.upstream.digest.hexdigest() == hashlib.sha256(CHUNK * 48).hexdigest()
    assert call.upstream.headers is not None
    assert call.upstream.headers["content-length"] == str(48 * len(CHUNK))
    assert "transfer-encoding" not in call.upstream.headers


@pytest.mark.parametrize("handler", ONE_PER_CLASS)
def test_a_body_without_a_declared_length_goes_on_chunked(handler: str) -> None:
    """Breaks if the BFF invents a length, or buffers to compute one."""
    call = _Call(handler, pieces=16, chunked=True)
    asyncio.run(call.run())
    assert call.status == 202, call.body
    assert call.upstream.headers is not None
    assert "content-length" not in call.upstream.headers
    assert call.upstream.headers["transfer-encoding"] == "chunked"
    assert call.upstream.delivered_at_first_piece == 1


@pytest.mark.parametrize(
    ("handler", "method", "path", "declared", "upstream_length"),
    [
        ("memory_proxy", "GET", "/memory/episodic/x.md", None, None),
        ("memory_proxy", "DELETE", "/memory/episodic/x.md", None, None),
        ("memory_proxy", "POST", "/memory/episodic", "0", "0"),
        ("memory_proxy", "PUT", "/memory/episodic/x.md", None, "0"),
        ("console_conversations", "GET", "/console/conversations", None, None),
        ("console_conversations", "POST", "/console/conversations", "0", "0"),
        ("chat_completions", "POST", "/v1/chat/completions", "0", "0"),
    ],
)
def test_a_request_that_declares_no_body_forwards_none(
    handler: str,
    method: str,
    path: str,
    declared: str | None,
    upstream_length: str | None,
) -> None:
    """Breaks if a bodiless request is re-framed (a GET sent on as chunked).

    The expected values are what the whole-body BFF sent at c03730d2 (measured,
    ADDENDUM-4 framing matrix): the change must not be visible here.
    """
    call = _Call(handler, pieces=0, method=method, path=path, declared=declared)
    asyncio.run(call.run())
    assert call.status == 202, call.body
    assert call.upstream.headers is not None
    assert call.upstream.total == 0
    assert "transfer-encoding" not in call.upstream.headers
    assert call.upstream.headers.get("content-length") == upstream_length


@pytest.mark.parametrize("handler", ONE_PER_CLASS)
def test_python_memory_does_not_grow_with_the_body(handler: str) -> None:
    """Breaks if any layer of this route joins the pieces into one body.

    16 MiB pass through (under every ceiling); every piece is the SAME object, so only a copy made by
    the BFF can raise the traced peak. The bound is an eighth of the body: a
    ratio, not a tuned figure.
    """
    pieces = 256
    size = pieces * len(CHUNK)
    call = _Call(handler, pieces=pieces)
    with _traced_growth() as growth:
        asyncio.run(call.run())
        grew = growth()
    assert call.status == 202, call.body
    assert call.upstream.total == size
    assert grew < size // 8, f"traced peak grew by {grew} bytes"


@pytest.mark.parametrize("handler", ONE_PER_CLASS)
def test_a_client_that_goes_away_mid_body_is_not_answered_as_done(handler: str) -> None:
    """Breaks if a cut-off body is passed off as a complete request."""
    call = _Call(handler, pieces=64, disconnect_after=3)
    with pytest.raises(ClientDisconnect):
        asyncio.run(call.run())
    assert call.status != 202
    assert call.upstream.completed is False
    assert call.upstream.pieces == 3


@pytest.mark.parametrize(
    "handler", (*ONE_PER_CLASS, "images_generations", "console_files", "console_images")
)
def test_a_body_over_the_ceiling_with_no_declared_length_is_only_a_413(
    handler: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if the last resort also reports the 413 as ``internal_error`` 500.

    One refusal, one class: the caller gets 413 ``request_too_large`` and no
    ``*.refused`` event says anything else about the same request.
    """
    small = 3 * len(CHUNK)
    _limits(
        monkeypatch,
        memory_max_body_bytes=small,
        json_max_body_bytes=small,
        console_files_max_body_bytes=small,
        image_request_max_bytes=small,
    )
    call = _Call(handler, pieces=8, chunked=True)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(call.run())
    assert call.status == 413, call.body
    assert b'"request_too_large"' in call.body
    refused = [r.getMessage() for r in caplog.records if ".refused" in r.getMessage()]
    # exactly the body layer's one line (ADDENDUM-5 B4), no ``*.refused`` of a last resort
    assert [line.split(" path=")[0] for line in refused] == [
        "request.refused code=request_too_large status=413"
    ]
    assert call.upstream.completed is False


def test_the_ceilings_are_the_memory_servers_own() -> None:
    """Breaks if a BFF ceiling drifts from the bound of the path it forwards to.

    Equalities with the server's own function, not typed figures: the general
    ceiling is the upload bound, the image ceiling the image bound, and a route
    that carries only JSON takes the bound of a JSON memory write.
    """
    defaults = request_limits.DEFAULTS
    assert defaults.memory_max_body_bytes == request_body_ceiling("/memory/upload")
    assert defaults.image_request_max_bytes == request_body_ceiling("/memory/images")
    assert defaults.json_max_body_bytes == request_body_ceiling("/memory/episodic")
    assert defaults.json_max_body_bytes < defaults.memory_max_body_bytes


@pytest.mark.parametrize(
    ("path", "setting"),
    [
        ("/memory/upload", "memory_max_body_bytes"),
        ("/memory/episodic/x.md", "memory_max_body_bytes"),
        ("/console/files", "console_files_max_body_bytes"),
        ("/console/images", "image_request_max_bytes"),
        ("/v1/chat/completions", "json_max_body_bytes"),
        ("/v1/images/generations", "json_max_body_bytes"),
        ("/v1/web/search", "json_max_body_bytes"),
        ("/console/conversations", "json_max_body_bytes"),
        ("/console/conversations/abc", "json_max_body_bytes"),
        ("/console/files/x.pdf/promote", "json_max_body_bytes"),
        ("/console/tool-favorites", "json_max_body_bytes"),
        ("/not-a-route", "json_max_body_bytes"),
    ],
)
def test_each_path_is_refused_one_byte_over_its_own_ceiling(
    path: str, setting: str
) -> None:
    """Breaks if a path takes another path's ceiling (declared length, unread)."""
    ceiling = getattr(request_limits.current(), setting)
    passed: list[int] = []
    refused: list[int] = []

    async def inner(scope: Any, _receive: Any, _send: Any) -> None:
        passed.append(int(dict(scope["headers"])[b"content-length"]))

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            refused.append(message["status"])

    async def receive() -> dict[str, Any]:  # pragma: no cover - never read
        raise AssertionError("a declared length is judged unread")

    middleware = BodyLimitMiddleware(inner)
    for declared in (ceiling, ceiling + 1):
        scope = {
            "type": "http",
            "path": path,
            "headers": [(b"content-length", str(declared).encode())],
        }
        asyncio.run(middleware(scope, receive, send))
    assert (passed, refused) == ([ceiling], [413])


# --- review r1 F1: a caller that stops sending must not hold the BFF ---------


@pytest.mark.parametrize("handler", (*ONE_PER_CLASS, "console_images"))
def test_a_body_that_stops_arriving_is_answered_408_and_never_forwarded_whole(
    handler: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if a silent caller keeps its upstream connection (no idle deadline).

    The deadline is 0 seconds, so the test waits for nothing: the third read
    finds no piece and the request ends there.
    """
    _limits(monkeypatch, body_idle_timeout_seconds=0)
    call = _Call(handler, pieces=64, stall_after=2)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(
            asyncio.wait_for(call.run(), 10)
        )  # a hang guard, never an assertion
    assert call.status == 408, call.body
    assert b'"request_body_timeout"' in call.body
    assert call.upstream.completed is False
    assert call.upstream.pieces == 2
    events = [r.getMessage() for r in caplog.records if ".refused" in r.getMessage()]
    assert len(events) == 1 and "code=request_body_timeout status=408" in events[0]


def test_bodies_in_flight_are_capped_below_the_upstream_pool(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if stalled bodies can use up every upstream connection.

    Two bodies stall; the third is refused 503 at once; a request with no body
    still passes; and every place is free once the stalled ones end. The refusal
    writes no audit row, so its one log line is its only trace.
    """
    defaults = request_limits.DEFAULTS
    assert defaults.max_bodies_in_flight < defaults.upstream_max_connections
    _limits(monkeypatch, max_bodies_in_flight=2)

    async def scenario() -> tuple[list[int], list[str], int, int]:
        release = asyncio.Event()
        passed: list[str] = []
        statuses: list[int] = []

        async def inner(scope: Any, receive: Any, _send: Any) -> None:
            passed.append(scope["path"])
            if scope["path"] == "/stalls":
                await release.wait()

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        middleware = BodyLimitMiddleware(inner)

        def scope(path: str, length: bytes | None) -> dict[str, Any]:
            headers = [] if length is None else [(b"content-length", length)]
            return {"type": "http", "path": path, "headers": headers}

        stalled = [
            asyncio.create_task(middleware(scope("/stalls", b"10"), receive, send))
            for _ in range(2)
        ]
        await asyncio.sleep(0)
        await middleware(scope("/third", b"10"), receive, send)
        await middleware(scope("/no-body", None), receive, send)
        held = middleware.bodies_in_flight
        release.set()
        await asyncio.gather(*stalled)
        return statuses, passed, held, middleware.bodies_in_flight

    with caplog.at_level(logging.DEBUG):
        statuses, passed, held, after = asyncio.run(scenario())
    events = [r.getMessage() for r in caplog.records if ".refused" in r.getMessage()]
    assert events == ["request.refused code=bff_busy status=503 path=/third"]
    assert statuses == [503]
    assert passed == ["/stalls", "/stalls", "/no-body"]
    assert (held, after) == (2, 0)


def _drive_middleware(
    inner: Any, messages: list[dict[str, Any]], headers: list[tuple[bytes, bytes]]
) -> tuple[list[int], BodyLimitMiddleware]:
    """Run ``inner`` behind the middleware; after ``messages`` the caller is silent."""
    statuses: list[int] = []
    left = list(messages)

    async def receive() -> dict[str, Any]:
        if left:
            return left.pop(0)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    middleware = BodyLimitMiddleware(inner)
    scope = {"type": "http", "path": "/v1/chat/completions", "headers": headers}
    asyncio.run(asyncio.wait_for(middleware(scope, receive, send), 10))
    return statuses, middleware


_PIECE = {"type": "http.request", "body": b"x", "more_body": True}
_LAST = {"type": "http.request", "body": b"x", "more_body": False}


def test_a_body_no_header_announced_is_bounded_in_time_and_takes_a_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the bounds depend on a framing header the caller chose to omit."""
    _limits(monkeypatch, body_idle_timeout_seconds=0)
    held: list[int] = []

    async def inner(_scope: Any, receive: Any, _send: Any) -> None:
        await receive()
        held.append(middleware_of[0].bodies_in_flight)
        await receive()

    middleware_of: list[BodyLimitMiddleware] = []
    original = BodyLimitMiddleware.__init__

    def remember(self: BodyLimitMiddleware, app: Any) -> None:
        original(self, app)
        middleware_of.append(self)

    monkeypatch.setattr(BodyLimitMiddleware, "__init__", remember)
    statuses, middleware = _drive_middleware(inner, [_PIECE], [])
    assert statuses == [408]
    assert held == [1]
    assert middleware.bodies_in_flight == 0


def test_the_place_is_free_as_soon_as_the_body_is_in() -> None:
    """Breaks if a long answer (a chat stream) keeps a body place while it runs."""
    seen: list[int] = []
    during: list[BodyLimitMiddleware] = []
    original = BodyLimitMiddleware.__init__

    async def inner(_scope: Any, receive: Any, send: Any) -> None:
        await receive()
        seen.append(during[0].bodies_in_flight)
        await receive()
        seen.append(during[0].bodies_in_flight)
        await send({"type": "http.response.start", "status": 200, "headers": []})

    def remember(self: BodyLimitMiddleware, app: Any) -> None:
        original(self, app)
        during.append(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(BodyLimitMiddleware, "__init__", remember)
        statuses, _ = _drive_middleware(
            inner, [_PIECE, _LAST], [(b"content-length", b"2")]
        )
    assert statuses == [200]
    assert seen == [1, 0]


def test_an_answer_already_started_is_never_cut_by_the_body_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a stream that listens for the disconnect dies of the idle deadline.

    The handler answers before the body is in, then waits on ``receive`` the way a
    streaming response does, and the caller stays silent. Counted in turns of the
    loop, never on the clock: the wait is still pending after the deadline (0 s).
    """
    _limits(monkeypatch, body_idle_timeout_seconds=0)
    ended: list[bool] = []

    async def inner(_scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        listening = asyncio.ensure_future(receive())
        for _ in range(5):
            await asyncio.sleep(0)
        ended.append(listening.done())
        listening.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await listening

    statuses, _ = _drive_middleware(inner, [], [(b"content-length", b"10")])
    assert statuses == [200]
    assert ended == [False]


def test_the_one_client_sends_through_the_upstream_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the client is built without the gate that bounds upstream requests."""
    built: list[dict[str, Any]] = []

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs)

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def get(self, *_args: Any, **_kwargs: Any) -> Any:
            raise httpx.ConnectError("no memory server in this test")

    monkeypatch.setattr(app_module.httpx, "AsyncClient", _Client)

    async def start() -> None:
        async with app_module.lifespan(create_app()):
            pass

    asyncio.run(start())
    transport = built[0]["transport"]
    assert isinstance(transport, GatedTransport)
    assert set(built[0]) == {"transport"}  # no second, fixed pool size beside the gate


def test_a_body_that_keeps_moving_is_cut_at_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a caller can hold a place for ever by sending one byte now and then."""
    _limits(monkeypatch, body_total_timeout_seconds=0)
    assert request_limits.current().body_idle_timeout_seconds > 0

    async def inner(_scope: Any, receive: Any, _send: Any) -> None:
        while (await receive()).get("more_body"):
            pass

    statuses, middleware = _drive_middleware(inner, [], [(b"content-length", b"10")])
    assert statuses == [408]
    assert middleware.bodies_in_flight == 0


def test_the_total_deadline_is_above_the_memory_servers() -> None:
    """Breaks if the BFF, which writes no audit row, cuts a moving upload before the
    memory server, which writes one, can answer its own 408."""
    from audittrace.config import Settings as ServerSettings  # noqa: PLC0415

    server = ServerSettings.model_fields["image_ingest_body_timeout_seconds"].default
    ours = request_limits.DEFAULTS
    assert ours.body_total_timeout_seconds == server + ours.body_idle_timeout_seconds
