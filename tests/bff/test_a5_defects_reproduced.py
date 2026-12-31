"""IR-1 ADDENDUM-6: the two BFF defects of the ADDENDUM-5 gate, reproduced BEHAVIOURALLY.

This file imports nothing ADDENDUM-6 adds, so it runs on the ADDENDUM-5 prototype (where it
must be RED) and on the ADDENDUM-6 prototype (GREEN). It drives the REAL lifespan.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

import bff.app as app_module
from bff import request_limits, request_limits_refresh
from bff.app import get_http_client, lifespan
from bff.config import Settings, get_settings

pytestmark = pytest.mark.limit_fetch

BASE = "http://memory-server.test"


def _settings() -> Settings:
    return Settings(
        exchange_client_secret="s3cr3t",
        orchestrator_base_url=BASE,
        request_limits_refresh_seconds=0.0001,
    )  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    get_settings.cache_clear()
    request_limits.reset_for_tests()
    yield
    get_settings.cache_clear()
    request_limits.reset_for_tests()


def _document(
    outcome: str = "valid", sha: str | None = "a" * 64, **changed: int
) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "sha256": sha,
        "limits": {**dataclasses.asdict(request_limits.DEFAULTS), **changed},
    }


class MemoryServer(httpx.AsyncBaseTransport):
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer, self.asked = answer, 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.asked += 1
        return httpx.Response(200, json=self.answer)


async def _turns(condition: Any, most: int = 20000) -> bool:
    for _ in range(most):
        if condition():
            return True
        await asyncio.sleep(0.0001)
    return False


def test_b2_one_full_moment_does_not_end_the_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate B2: every upstream place is taken for a moment; when places are free again the
    refresh must still be fetching, and a changed policy must arrive."""
    servers: list[MemoryServer] = []

    def transport(**_kwargs: Any) -> MemoryServer:
        servers.append(MemoryServer(_document(json_max_body_bytes=4002)))
        return servers[-1]

    monkeypatch.setattr(app_module.httpx, "AsyncHTTPTransport", transport)
    monkeypatch.setattr(app_module, "get_settings", lambda: _settings())

    async def scenario() -> tuple[bool, bool]:
        async with lifespan(FastAPI()):
            assert await _turns(
                lambda: request_limits.current().json_max_body_bytes == 4002
            ), "control: the first fetch works"
            gate = get_http_client()._transport.gate
            limit = request_limits.current().upstream_max_connections
            monkeypatch.setattr(
                request_limits,
                "_current",
                dataclasses.replace(
                    request_limits.current(), upstream_acquire_timeout_seconds=0
                ),
            )
            gate.in_use += limit  # the full moment
            for _ in range(200):
                await asyncio.sleep(0.0001)
            gate.in_use -= limit  # places are free again
            for server in servers:
                server.answer = _document(json_max_body_bytes=4003, sha="b" * 64)
            asked = sum(s.asked for s in servers)
            fetching = await _turns(
                lambda: sum(s.asked for s in servers) >= asked + 5, 3000
            )
            arrived = await _turns(
                lambda: request_limits.current().json_max_body_bytes == 4003, 3000
            )
            return fetching, arrived

    fetching, arrived = asyncio.run(asyncio.wait_for(scenario(), 30))
    assert (fetching, arrived) == (True, True)


def test_s2_the_defaults_answered_during_a_store_outage_do_not_lift_a_stricter_policy() -> (
    None
):
    """Gate S2: a policy of 1 body per user is in force; the memory server then answers 200 with
    the DEFAULTS and outcome stale (its store has been away longer than its serve-stale
    window). 1 must not become 8."""

    async def scenario() -> int:
        server = MemoryServer(_document(max_bodies_in_flight_per_user=1))
        async with httpx.AsyncClient(transport=server) as client:
            await request_limits_refresh.refresh_once(client, _settings())
            assert request_limits.current().max_bodies_in_flight_per_user == 1, (
                "control"
            )
            server.answer = _document("stale", None)
            await request_limits_refresh.refresh_once(client, _settings())
        return request_limits.current().max_bodies_in_flight_per_user

    assert asyncio.run(scenario()) == 1
