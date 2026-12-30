"""IR-1 operator decisions of 2026-12-30: ONE per-user image cap for the two upload paths
(A1), and an aborted upload is one WARNING line, never a traceback.

The requests run through the real application at the ASGI boundary (the harness of
``test_request_limits_bff``). No test waits on the clock.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

import httpx
import pytest

from bff import image_uploads, request_limits
from bff.memory_proxy import is_image_upload
from tests.bff.test_request_limits_bff import (  # noqa: F401 - autouse fixture
    PIECE,
    Caller,
    Upstream,
    _each_token_is_its_own_user,
    _run,
    _settings,
    _until,
    running,
)

MEMORY, CONSOLE = "/memory/images", "/console/images"
LINE = "request.refused code=upload_in_flight_limit status=429 path={} sub=user-a"


def _policy(**fields: int) -> None:
    """A policy change, the way the refresh task applies one."""
    request_limits.adopt(dataclasses.replace(request_limits.current(), **fields), "f")


async def _held(start: Any, upstream: Upstream, *paths: str) -> list[Caller]:
    held = [Caller(path, "user-a") for path in paths]
    before = upstream.started
    for caller in held:
        start(caller)
    await _until(lambda: upstream.started == before + len(held))
    return held


def _outcome(path: str, *held: str, user: str = "user-a") -> Caller:
    """The next request on ``path`` while the uploads on ``held`` are unanswered."""

    async def scenario() -> Caller:
        upstream = Upstream()
        upstream.hold = asyncio.Event()
        async with running(upstream) as start:
            await _held(start, upstream, *held)
            next_one = Caller(path, user)
            started = upstream.started
            task = start(next_one)
            await _until(lambda: task.done() or upstream.started > started)
            return next_one

    return _run(scenario())


@pytest.mark.parametrize(
    ("held", "path"),
    [
        ((MEMORY, MEMORY), MEMORY),
        ((CONSOLE, MEMORY), CONSOLE),
        ((CONSOLE, MEMORY), MEMORY),
        ((CONSOLE, CONSOLE), MEMORY),
    ],
)
def test_the_two_upload_paths_share_one_count_per_user(
    held: tuple[str, ...], path: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if a user can hold the image number on EACH path."""
    with caplog.at_level(logging.DEBUG):
        refused = _outcome(path, *held)
    assert (refused.status, refused.delivered) == (429, 0), refused.body
    assert b'"upload_in_flight_limit"' in refused.body
    lines = [r.getMessage() for r in caplog.records if "status=429" in r.getMessage()]
    assert lines == [LINE.format(path)]


def test_another_user_is_not_counted() -> None:
    assert _outcome(MEMORY, MEMORY, MEMORY, user="user-b").status is None


@pytest.mark.parametrize(
    "spelled",
    [
        "/memory/images/",
        "/memory//images",
        "/memory/images?x=1",  # an encoded ? in the path: cut off when sent on
        "/memory/images#x",
        "/memory/%69mages",  # sent on as it is, and decoded by the memory server
    ],
)
def test_another_spelling_of_the_upload_path_is_counted(spelled: str) -> None:
    """Breaks if the count is taken from the text the caller sent, not from the
    path the memory server is asked."""
    assert _outcome(spelled, MEMORY, MEMORY).status == 429


@pytest.mark.parametrize("path", ["/memory/upload", "/memory/episodic"])
def test_the_other_memory_routes_are_not_images(path: str) -> None:
    assert _outcome(path, MEMORY, MEMORY).status is None


def test_uploads_to_other_memory_routes_take_no_image_place() -> None:
    others = ("/memory/upload", "/memory/upload", "/memory/episodic")
    assert _outcome(MEMORY, *others).status is None


@pytest.mark.parametrize(("number", "status"), [(1, 429), (3, None)])
def test_a_policy_change_of_the_number_applies_to_both_paths(
    number: int, status: int | None
) -> None:
    held = (MEMORY,) if number == 1 else (MEMORY, CONSOLE)
    for path in (MEMORY, CONSOLE):
        request_limits.reset_for_tests()
        image_uploads.reset_for_tests()
        _policy(image_uploads_in_flight_per_user=number)
        assert _outcome(path, *held).status == status, path


class _Answering(Upstream):
    def __init__(self, ending: str) -> None:
        super().__init__()
        self.ending = ending

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.ending == "unreachable":
            raise httpx.ConnectError("no route")
        answer = await super().handle_async_request(request)
        return (
            httpx.Response(int(self.ending), json={}) if self.ending != "ok" else answer
        )


@pytest.mark.parametrize("path", [MEMORY, CONSOLE])
@pytest.mark.parametrize(
    "ending", ["ok", "403", "unreachable", "abort", "timeout", "cancelled"]
)
def test_the_place_is_free_after_every_way_a_request_ends(
    path: str, ending: str
) -> None:
    """Breaks if any exit path keeps the user's place."""
    if ending == "timeout":
        _policy(body_idle_timeout_seconds=0)

    async def scenario() -> int | None:
        upstream = _Answering(ending if ending in {"403", "unreachable"} else "ok")
        upstream.hold = asyncio.Event() if ending == "cancelled" else None
        async with running(upstream) as start:
            stall = {"abort": 4, "timeout": 2}.get(ending)
            caller = Caller(
                path, "user-a", stall_after=stall if ending == "timeout" else None
            )
            if ending == "abort":
                caller.pieces, caller.stall_after = 4, None
                caller.receive = _cut(caller)  # type: ignore[method-assign]
            task = start(caller)
            if ending == "cancelled":
                await _until(lambda: upstream.started == 1)
                assert image_uploads._in_flight == {"user-a": 1}
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return caller.status

    status = _run(scenario())
    expected = {"ok": 202, "403": 403, "timeout": 408, "abort": None, "cancelled": None}
    assert status == expected.get(ending, 502)
    assert image_uploads._in_flight == {}


def _cut(caller: Caller) -> Any:
    """A caller that leaves after two pieces."""

    async def receive() -> dict[str, Any]:
        if caller.delivered >= 2:
            return {"type": "http.disconnect"}
        caller.delivered += 1
        return {"type": "http.request", "body": PIECE, "more_body": True}

    return receive


# --- an aborted upload is one WARNING line -------------------------------------------------


@pytest.mark.parametrize("path", [MEMORY, CONSOLE, "/v1/chat/completions"])
def test_a_caller_that_leaves_mid_upload_is_one_warning_and_no_error(
    path: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if the abort escapes the application (the server then logs it as an
    ERROR with a traceback), or if the line does not say who, where and how far."""
    trace = "4bf92f3577b34da6a3ce929d0e0e4736"

    async def scenario() -> int | None:
        async with running(Upstream()) as start:
            caller = Caller(path, "user-a", pieces=64)
            caller.scope["headers"].append(
                (b"traceparent", f"00-{trace}-00f067aa0ba902b7-01".encode())
            )
            caller.receive = _cut(caller)  # type: ignore[method-assign]
            await start(caller)  # raises if the abort escapes
            return caller.status

    with caplog.at_level(logging.DEBUG):
        assert _run(scenario()) is None
    aborted = [r for r in caplog.records if "client_disconnect" in r.getMessage()]
    assert [(r.levelname, r.getMessage(), r.exc_info) for r in aborted] == [
        (
            "WARNING",
            f"request.aborted code=client_disconnect path={path} sub=user-a "
            f"inbound_trace_id={trace} received={2 * len(PIECE)}",
            None,
        )
    ]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# --- what counts as an image upload --------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "PATCH"])
def test_only_a_post_is_an_image_upload(method: str) -> None:
    assert is_image_upload(method, "images", _settings()) is False
    assert is_image_upload("POST", "images", _settings()) is True


@pytest.mark.parametrize(
    "suffix", ["images/x", "imagesx", "images;x", "upload/images", "image", ""]
)
def test_only_the_images_path_itself_is_an_image_upload(suffix: str) -> None:
    assert is_image_upload("POST", suffix, _settings()) is False
