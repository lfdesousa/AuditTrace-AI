"""IMAGES-AUDITED AC9 -- the digest of the upstream body never runs on the event loop.

Structural, no wall-clock bound: the digest is replaced by a function that BLOCKS on a
``threading.Event`` the test controls. While it is blocked the generation request is
provably in flight (the task is not done), and ``/health`` is still served by the SAME loop:
if the digest ran on the loop, ``/health`` could not be answered until the Event was set
(a deadlock the test would time out on, never a pass). The thread that runs the digest is
asserted to be another thread.

Neuter: call ``digest_response(body)`` inline (drop ``asyncio.to_thread``) -> the ``/health``
request never completes while the digest is blocked -> RED.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import pytest

from audittrace import config, dependencies
from audittrace.routes import images
from audittrace.server import create_app
from tests._evidence_rig import bearer, identity
from tests._images_rig import (
    JPEG,
    PATH,
    QUERY_SCOPE,
    USER,
    FakeUpstream,
    good_request,
    image_body,
    ok,
)


async def test_health_is_served_while_the_digest_is_blocked(
    monkeypatch: pytest.MonkeyPatch, test_container: Any
) -> None:
    started, release = threading.Event(), threading.Event()
    digest_thread: list[int] = []
    original = images.digest_response

    def blocked(body: bytes) -> Any:
        digest_thread.append(threading.get_ident())
        started.set()
        assert release.wait(30), "the test never released the digest"
        return original(body)

    monkeypatch.setattr(images, "digest_response", blocked)
    with FakeUpstream() as fake:
        fake.respond = lambda _i: ok(image_body(JPEG))
        monkeypatch.setenv("AUDITTRACE_IMAGES_URL", fake.base_url)
        config.get_settings.cache_clear()
        monkeypatch.setattr(dependencies, "container", test_container)
        app = create_app()
        loop_thread = threading.get_ident()
        try:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://test"
                ) as http:
                    with identity(USER, QUERY_SCOPE):
                        generation = asyncio.create_task(
                            http.post(PATH, json=good_request(), headers=bearer(USER))
                        )
                        assert await asyncio.to_thread(started.wait, 30)
                        health = await http.get("/health")
                        in_flight = not generation.done()
                        release.set()
                        response = await generation
        finally:
            release.set()
            config.get_settings.cache_clear()
    assert health.status_code == 200
    assert in_flight, "control: the digest was still running when /health answered"
    assert response.status_code == 200
    assert digest_thread and digest_thread[0] != loop_thread
