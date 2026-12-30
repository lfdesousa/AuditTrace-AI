"""IR-1 ADDENDUM-5: the BFF's limits are the runtime policy's, and one user cannot take the places.

* gate S1: a per-user cap on bodies in flight on EVERY route that carries one;
* gate S3: the 429 leaves a log line;
* gate S2: upstream places with an acquire timeout and an honest 503;
* operator decision 2026-12-30: no limit is a setting, an environment variable or a literal at
  its use site: every field of the policy has a probe that shows the behaviour following it.

The requests run through the real application at the ASGI boundary; the upstream is a transport
that consumes the body piece by piece. Stalls are callers that never send again and 0 s deadlines:
no test waits on the clock (``wait_for`` is a hang guard, never an assertion).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

import bff.app as app_module
from bff import (
    console_image_limits,
    image_uploads,
    request_limits,
    request_limits_refresh,
)
from bff.app import create_app, get_http_client
from bff.body_limit_middleware import BodyLimitMiddleware
from bff.chat_scopes import CHAT_SCOPE_STRING
from bff.config import Settings, get_settings
from bff.upstream_busy_error import UpstreamBusyError
from bff.upstream_gate import GatedTransport, UpstreamGate

BASE = "http://memory-server.test"
PIECE = b"x" * 1024
ROUTES = {
    "chat_completions": "/v1/chat/completions",
    "images_generations": "/v1/images/generations",
    "web_search": "/v1/web/search",
    "memory_proxy": "/memory/upload",
    "console_files": "/console/files",
    "console_images": "/console/images",
    "console_conversations": "/console/conversations",
    "console_presets": "/console/presets",
    "console_prompts": "/console/prompts",
    "console_chat_projects": "/console/chat-projects",
    "console_file_records": "/console/file-records",
    "console_agents": "/console/agents",
    "console_conversation_tags": "/console/conversation-tags",
    "console_tool_favorites": "/console/tool-favorites",
}
EVERY_ROUTE = pytest.mark.parametrize("path", sorted(ROUTES.values()))


def _settings() -> Settings:
    return Settings(exchange_client_secret="s3cr3t", orchestrator_base_url=BASE)  # type: ignore[call-arg]


def _limits(monkeypatch: pytest.MonkeyPatch, **fields: int) -> None:
    monkeypatch.setattr(
        request_limits,
        "_current",
        dataclasses.replace(request_limits.current(), **fields),
    )


@pytest.fixture(autouse=True)
def _each_token_is_its_own_user(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def claims(token: str, *_args: object, **_kwargs: object) -> dict[str, str]:
        return {
            "sub": token,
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


class Upstream(httpx.AsyncBaseTransport):
    """Consumes every body piece by piece; ``hold`` keeps the answers back."""

    def __init__(self) -> None:
        self.pieces: dict[str, int] = {}
        self.hold: asyncio.Event | None = None
        self.started = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if "/refusals" in str(request.url):
            await request.aread()
            return httpx.Response(204)
        self.started += 1
        who = request.headers.get("x-test-caller", "?")
        assert isinstance(request.stream, httpx.AsyncByteStream)
        async for piece in request.stream:
            if piece:
                self.pieces[who] = self.pieces.get(who, 0) + 1
        if self.hold is not None:
            await self.hold.wait()
        return httpx.Response(202, json={"ok": True})


class Caller:
    """One request of one user: ``pieces`` pieces, silent for ever after ``stall_after``."""

    def __init__(
        self, path: str, user: str, *, pieces: int = 4, stall_after: int | None = None
    ) -> None:
        self.user, self.pieces, self.stall_after = user, pieces, stall_after
        self.delivered = 0
        self.status: int | None = None
        self.body = b""
        self.scope: dict[str, Any] = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
            "root_path": "", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
            "headers": [
                (b"authorization", f"Bearer {user}".encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(pieces * len(PIECE)).encode()),
            ],
        }  # fmt: skip

    async def receive(self) -> dict[str, Any]:
        if self.stall_after is not None and self.delivered >= self.stall_after:
            await asyncio.Event().wait()
        if self.delivered >= self.pieces:
            return {"type": "http.disconnect"}
        self.delivered += 1
        return {
            "type": "http.request",
            "body": PIECE,
            "more_body": self.delivered < self.pieces,
        }

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")


@contextlib.asynccontextmanager
async def running(upstream: httpx.AsyncBaseTransport):  # type: ignore[no-untyped-def]
    """ONE application (so one set of counters) and the tasks started against it."""
    app = create_app()
    app.dependency_overrides[get_settings] = _settings
    tasks: list[asyncio.Task[None]] = []
    async with httpx.AsyncClient(transport=upstream) as client:
        app.dependency_overrides[get_http_client] = lambda: client

        def start(caller: Caller) -> asyncio.Task[None]:
            task = asyncio.create_task(app(caller.scope, caller.receive, caller.send))
            tasks.append(task)
            return task

        try:
            yield start
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _until(condition: Any) -> None:
    """Turns of the loop until ``condition()``; the hang guard is the caller's ``wait_for``."""
    while not condition():
        await asyncio.sleep(0)


def _run(scenario: Any) -> Any:
    return asyncio.run(asyncio.wait_for(scenario, 20))


def _middleware(app: Any) -> BodyLimitMiddleware:
    layer = app.middleware_stack
    while not isinstance(layer, BodyLimitMiddleware):
        layer = layer.app
    return layer


# --- gate S1: one user, every route --------------------------------------------------------


@EVERY_ROUTE
def test_one_user_is_refused_over_their_number_of_bodies_and_another_user_is_not(
    path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if a route forwards a body without counting it against its verified user.

    User a stalls 2 bodies (the number allowed); a's third is refused 429 with not one piece
    forwarded and exactly one log line (S3); user b's body on the same route passes.
    """
    _limits(
        monkeypatch, max_bodies_in_flight_per_user=2, image_uploads_in_flight_per_user=9
    )

    async def scenario() -> tuple[Caller, Caller, Upstream]:
        upstream = Upstream()
        async with running(upstream) as start:
            stalled = [Caller(path, "user-a", stall_after=1) for _ in range(2)]
            for caller in stalled:
                caller.scope["headers"].append((b"x-test-caller", b"stalled"))
                start(caller)
            await _until(
                lambda: upstream.started == 2
            )  # both bodies are claimed and open upstream
            third, other = Caller(path, "user-a"), Caller(path, "user-b")
            await start(third)
            await start(other)
            return third, other, upstream

    with caplog.at_level(logging.DEBUG):
        third, other, upstream = _run(scenario())
    assert third.status == 429, third.body
    assert b'"body_in_flight_limit"' in third.body
    assert third.delivered == 0  # refused before a byte of it was read
    assert other.status == 202, other.body
    lines = [r.getMessage() for r in caplog.records if "status=429" in r.getMessage()]
    assert lines == [
        f"request.refused code=body_in_flight_limit status=429 path={path} sub=user-a"
    ]


def test_the_users_place_is_free_as_soon_as_the_body_is_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a long answer (a chat stream) keeps the user's body place while it runs."""
    _limits(monkeypatch, max_bodies_in_flight_per_user=1)

    async def scenario() -> tuple[Caller, Caller]:
        upstream = Upstream()
        upstream.hold = asyncio.Event()  # the answer of the first never comes
        async with running(upstream) as start:
            first, second = (Caller("/v1/chat/completions", "user-a") for _ in range(2))
            start(first)
            await _until(
                lambda: first.delivered == first.pieces and upstream.started == 1
            )
            start(second)
            await _until(lambda: second.delivered == second.pieces)
            return first, second

    first, second = _run(scenario())
    assert (first.status, second.status) == (
        None,
        None,
    )  # both carried, neither refused


def test_the_image_route_holds_two_uploads_per_user_until_they_are_answered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if the image number is not 2, is freed before the answer, or refuses silently."""
    assert request_limits.DEFAULTS.image_uploads_in_flight_per_user == 2

    async def scenario() -> tuple[Caller, Caller, int]:
        upstream = Upstream()
        upstream.hold = asyncio.Event()
        async with running(upstream) as start:
            held = [Caller("/console/images", "user-a") for _ in range(2)]
            for caller in held:
                start(caller)
            await _until(
                lambda: (
                    all(c.delivered == c.pieces for c in held) and upstream.started == 2
                )
            )
            third, other = (
                Caller("/console/images", "user-a"),
                Caller("/console/images", "user-b"),
            )
            await start(third)
            start(other)
            await _until(lambda: upstream.started == 3)
            return third, other, upstream.started

    with caplog.at_level(logging.DEBUG):
        third, other, started = _run(scenario())
    assert third.status == 429, third.body
    assert b'"upload_in_flight_limit"' in third.body
    assert third.delivered == 0
    assert (other.status, started) == (None, 3)  # the other user's upload is on its way
    lines = [r.getMessage() for r in caplog.records if "status=429" in r.getMessage()]
    assert lines == [
        "request.refused code=upload_in_flight_limit status=429 path=/console/images sub=user-a"
    ]


def test_sixty_four_slow_bodies_of_one_user_leave_the_other_users_their_places() -> (
    None
):
    """The gate's run (S1), at the default numbers: breaks if one user can fill the BFF.

    64 bodies of ONE user never end. With the default per-user number only that many are held;
    the rest are refused 429, and 8 requests with a body of another user are all carried.
    """
    limits = request_limits.DEFAULTS
    assert limits.max_bodies_in_flight_per_user < limits.max_bodies_in_flight

    async def scenario() -> tuple[list[int | None], list[int | None], int]:
        upstream = Upstream()
        async with running(upstream) as start:
            slow = [
                Caller("/memory/upload", "user-a", stall_after=1) for _ in range(64)
            ]
            for caller in slow:
                start(caller)
            await _until(
                lambda: sum(c.status == 429 for c in slow) + upstream.started >= 64
            )
            others = [Caller("/console/conversations", "user-b") for _ in range(8)]
            for caller in others:
                await start(caller)
            return (
                [c.status for c in slow],
                [c.status for c in others],
                upstream.started,
            )

    slow, others, _started = _run(scenario())
    assert slow.count(None) == limits.max_bodies_in_flight_per_user
    assert slow.count(429) == 64 - limits.max_bodies_in_flight_per_user
    assert others == [202] * 8


# --- gate S2: upstream places ---------------------------------------------------------------


class _Answer(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        yield b"{}"

    async def aclose(self) -> None:
        self.closed = True


class _Opens(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.answers: list[_Answer] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/breaks":
            raise httpx.ConnectError("down")
        self.answers.append(_Answer())
        return httpx.Response(200, stream=self.answers[-1])


def test_an_upstream_place_is_held_until_the_answer_is_closed_and_given_back_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a place leaks (failed request) or is freed while the answer is still open."""
    _limits(monkeypatch, upstream_max_connections=2, upstream_acquire_timeout_seconds=0)

    async def scenario() -> tuple[list[int], str]:
        gate, seen = UpstreamGate(), []
        async with httpx.AsyncClient(
            transport=GatedTransport(_Opens(), gate)
        ) as client:
            with contextlib.suppress(httpx.ConnectError):
                await client.get("http://x/breaks")
            seen.append(gate.in_use)
            first = await client.send(
                client.build_request("GET", "http://x/a"), stream=True
            )
            second = await client.send(
                client.build_request("GET", "http://x/b"), stream=True
            )
            seen.append(gate.in_use)
            try:
                await client.get("http://x/c")
                third = "carried"
            except UpstreamBusyError:
                third = "busy"
            await first.aclose()
            seen.append(gate.in_use)
            await (await client.get("http://x/d")).aclose()
            await second.aclose()
            seen.append(gate.in_use)
        return seen, third

    seen, third = _run(scenario())
    assert (seen, third) == ([0, 2, 1, 0], "busy")


def test_a_request_that_finds_no_upstream_place_is_answered_503_with_a_log_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if a full upstream makes a caller wait for the upstream timeout, or answers 5xx
    as an internal error. One answer is pending upstream and holds the only place."""
    _limits(monkeypatch, upstream_max_connections=1, upstream_acquire_timeout_seconds=0)

    async def scenario() -> Caller:
        upstream = Upstream()
        upstream.hold = asyncio.Event()
        gated = GatedTransport(upstream, UpstreamGate())
        async with running(gated) as start:
            pending = Caller("/v1/chat/completions", "user-a")
            start(pending)
            await _until(
                lambda: upstream.started == 1 and pending.delivered == pending.pieces
            )
            late = Caller("/console/conversations", "user-b")
            await start(late)
            return late

    with caplog.at_level(logging.DEBUG):
        late = _run(scenario())
    assert late.status == 503, late.body
    assert b'"bff_busy"' in late.body
    refused = [r.getMessage() for r in caplog.records if ".refused" in r.getMessage()]
    assert refused == [
        "request.refused code=bff_busy status=503 path=/console/conversations"
    ]


def test_a_changed_upstream_number_applies_to_the_next_request_without_a_new_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the number is fixed when the client is built (a policy change needs a restart)."""
    _limits(monkeypatch, upstream_max_connections=1, upstream_acquire_timeout_seconds=0)

    async def scenario() -> tuple[int, str]:
        gate = UpstreamGate()
        await gate.enter()
        _limits(monkeypatch, upstream_max_connections=3)
        await gate.enter()
        await gate.enter()
        raised = gate.in_use
        _limits(monkeypatch, upstream_max_connections=1)
        gate.leave()
        try:
            await gate.enter()
        except UpstreamBusyError:
            return raised, "busy"
        return raised, "entered"

    assert _run(scenario()) == (3, "busy")


# --- the limits are the policy's --------------------------------------------------------------


def test_no_limit_is_a_setting() -> None:
    """Breaks if a limit can still be set by an environment variable (so by a chart value)."""
    retired = {
        "max_request_body_bytes", "console_images_max_body_bytes",
        "console_images_max_in_flight_per_user",
    }  # fmt: skip
    assert (set(request_limits.FIELDS) | retired) & set(Settings.model_fields) == set()


def _ceiling_probe(path: str) -> Any:
    def probe(value: int) -> bool:
        passed: list[int] = []

        async def inner(scope: Any, _receive: Any, _send: Any) -> None:
            passed.append(1)

        async def send(_message: dict[str, Any]) -> None:
            return None

        async def receive() -> dict[str, Any]:
            raise AssertionError("judged unread")

        for declared in (value, value + 1):
            scope = {
                "type": "http",
                "path": path,
                "headers": [(b"content-length", str(declared).encode())],
            }
            asyncio.run(BodyLimitMiddleware(inner)(scope, receive, send))
        return passed == [1]

    return probe


def _stalls(
    headers: list[tuple[bytes, bytes]], *, pieces: int = 0, total: bool = False
) -> Any:
    def probe(value: int) -> bool:
        if value != 0:
            return False  # the probe value of a deadline is 0: nothing waits
        statuses: list[int] = []
        left = [{"type": "http.request", "body": b"x", "more_body": True}] * pieces

        async def receive() -> dict[str, Any]:
            if left:
                return left.pop()
            await asyncio.Event().wait()
            raise AssertionError

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        async def inner(_scope: Any, receive: Any, _send: Any) -> None:
            while (await receive()).get("more_body"):
                pass

        scope = {"type": "http", "path": "/v1/chat/completions", "headers": headers}
        asyncio.run(
            asyncio.wait_for(BodyLimitMiddleware(inner)(scope, receive, send), 10)
        )
        return statuses == [408]

    return probe


def _in_flight_probe(value: int) -> bool:
    async def scenario() -> list[int]:
        release, statuses = asyncio.Event(), []

        async def inner(_scope: Any, _receive: Any, _send: Any) -> None:
            await release.wait()

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        middleware = BodyLimitMiddleware(inner)
        scope = {"type": "http", "path": "/x", "headers": [(b"content-length", b"1")]}
        tasks = [
            asyncio.create_task(middleware(dict(scope), None, send))
            for _ in range(value + 1)
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*tasks)
        return statuses

    return asyncio.run(scenario()) == [503]


def _per_user_probe(path: str, code: bytes) -> Any:
    def probe(value: int) -> bool:
        async def scenario() -> list[int | None]:
            upstream = Upstream()
            upstream.hold = asyncio.Event()
            async with running(upstream) as start:
                held = [Caller(path, "user-a", stall_after=1) for _ in range(value)]
                for caller in held:
                    start(caller)
                await _until(
                    lambda: (
                        upstream.started + sum(c.status == 429 for c in held) >= value
                    )
                )
                over = Caller(path, "user-a")
                start(over)
                await _until(
                    lambda: over.status is not None or upstream.started > value
                )
                return [c.status for c in held] + [over.status, int(code in over.body)]

        return bool(_run(scenario()) == [None] * value + [429, 1])

    return probe


def _upstream_probe(value: int) -> bool:
    async def scenario() -> int:
        gate, entered = UpstreamGate(), 0
        with contextlib.suppress(UpstreamBusyError):
            for _ in range(value + 1):
                await gate.enter()
                entered += 1
        return entered

    return asyncio.run(scenario()) == value


def _acquire_probe(value: int) -> bool:
    """With the probe value the waiter is refused; with a long one it is still waiting."""

    async def scenario() -> str:
        gate = UpstreamGate()
        for _ in range(request_limits.current().upstream_max_connections):
            await gate.enter()
        waiter = asyncio.ensure_future(gate.enter())
        for _ in range(5):
            await asyncio.sleep(0)
        if not waiter.done():
            waiter.cancel()
            return "waiting"
        return (
            "busy" if isinstance(waiter.exception(), UpstreamBusyError) else "entered"
        )

    return value == 0 and asyncio.run(scenario()) == "busy"


def _told_to_the_console(field: str) -> Any:
    def probe(value: int) -> bool:
        return console_image_limits.answer()["limits"][field] == value

    return probe


LENGTH = [(b"content-length", b"10")]
#: field -> (a value no default has, the observation that holds only with that value in force)
PROBES: dict[str, tuple[int, Any]] = {
    "memory_max_body_bytes": (4001, _ceiling_probe("/memory/upload")),
    "json_max_body_bytes": (4002, _ceiling_probe("/v1/chat/completions")),
    "console_files_max_body_bytes": (4003, _ceiling_probe("/console/files")),
    "image_request_max_bytes": (4004, _ceiling_probe("/console/images")),
    "body_idle_timeout_seconds": (0, _stalls(LENGTH)),
    "body_total_timeout_seconds": (0, _stalls(LENGTH, pieces=3, total=True)),
    "max_bodies_in_flight": (3, _in_flight_probe),
    "max_bodies_in_flight_per_user": (
        3,
        _per_user_probe("/memory/upload", b"body_in_flight_limit"),
    ),
    "image_uploads_in_flight_per_user": (
        3,
        _per_user_probe("/console/images", b"upload_in_flight_limit"),
    ),
    "upstream_max_connections": (3, _upstream_probe),
    "upstream_acquire_timeout_seconds": (0, _acquire_probe),
    "console_discard_timeout_seconds": (
        4005,
        _told_to_the_console("console_discard_timeout_seconds"),
    ),
    "console_discard_max_bytes": (
        4006,
        _told_to_the_console("console_discard_max_bytes"),
    ),
}


def test_every_field_of_the_policy_has_a_probe() -> None:
    """Breaks when a limit is added without the proof that the code follows it."""
    assert set(PROBES) == set(request_limits.FIELDS)


@pytest.mark.parametrize("field", sorted(PROBES))
def test_the_behaviour_follows_the_policy_field(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if the use site holds a literal or a setting instead of reading the policy.

    The probe value differs from every default, the observation holds only with that value,
    and it does NOT hold while the default is in force (the control)."""
    value, probe = PROBES[field]
    assert getattr(request_limits.DEFAULTS, field) != value
    extra = (
        {"upstream_max_connections": 2, "upstream_acquire_timeout_seconds": 3600}
        if field == "upstream_acquire_timeout_seconds"
        else {}
    )
    if field == "upstream_max_connections":
        extra = {"upstream_acquire_timeout_seconds": 0}
    if field == "body_total_timeout_seconds":
        extra = {"body_idle_timeout_seconds": 3600}
    if field == "max_bodies_in_flight_per_user":
        extra = {"image_uploads_in_flight_per_user": 99}
    if field == "image_uploads_in_flight_per_user":
        extra = {"max_bodies_in_flight_per_user": 99}
    _limits(monkeypatch, **extra)
    if value != 0 and field not in ("upstream_max_connections",):
        assert not probe(value), (
            "the control: the observation must not hold at the default"
        )
    _limits(monkeypatch, **{field: value})
    assert probe(value)


# --- how the BFF gets the policy ----------------------------------------------------------------


def _document(**changed: int) -> dict[str, Any]:
    limits = {**dataclasses.asdict(request_limits.DEFAULTS), **changed}
    return {"outcome": "valid", "sha256": "a" * 64, "limits": limits}


def _fetch(handler: Any) -> bool:
    async def run() -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await request_limits_refresh.refresh_once(client, _settings())

    return asyncio.run(run())


def test_a_fetched_policy_is_in_force_at_the_next_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if the BFF does not ask the memory server, or asks and does not apply."""
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url}")
        return httpx.Response(200, json=_document(json_max_body_bytes=4002))

    with caplog.at_level(logging.INFO):
        assert _fetch(answer) is True
    assert seen == [f"GET {BASE}/system/request-limits/effective"]
    assert request_limits.current().json_max_body_bytes == 4002
    assert request_limits.sha256() == "a" * 64
    assert _ceiling_probe("/v1/chat/completions")(4002)
    assert [
        r.getMessage() for r in caplog.records if "request_limits." in r.getMessage()
    ] == ["request_limits.changed sha256=" + "a" * 64]


@pytest.mark.parametrize(
    "broken",
    [
        lambda _r: httpx.Response(503),
        lambda _r: httpx.Response(200, content=b"not json"),
        lambda _r: httpx.Response(
            200, json={"outcome": "valid", "limits": {"json_max_body_bytes": 1}}
        ),
        lambda _r: httpx.Response(200, json=_document(max_bodies_in_flight=-1)),
        lambda _r: httpx.Response(200, json=_document(body_idle_timeout_seconds=True)),
    ],
    ids=["unreachable", "not_json", "a_field_missing", "negative", "boolean"],
)
def test_a_failed_fetch_keeps_the_last_good_policy(
    broken: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if an unreachable memory server or an unusable answer changes a limit in force."""
    assert _fetch(
        lambda _r: httpx.Response(200, json=_document(json_max_body_bytes=4002))
    )
    with caplog.at_level(logging.INFO):
        assert _fetch(broken) is False
    assert request_limits.current().json_max_body_bytes == 4002
    assert request_limits.sha256() == "a" * 64
    failed = [
        r.getMessage()
        for r in caplog.records
        if "request_limits.fetch_failed" in r.getMessage()
    ]
    assert len(failed) == 1 and failed[0].endswith("kept_sha256=" + "a" * 64)


def test_before_any_answer_the_built_in_defaults_apply() -> None:
    """Breaks if the BFF needs the memory server to be up before it bounds anything."""
    assert _fetch(lambda _r: httpx.Response(503)) is False
    assert request_limits.current() == request_limits.DEFAULTS
    assert request_limits.sha256() is None
