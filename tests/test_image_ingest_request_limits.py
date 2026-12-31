"""IR-1 ADDENDUM-6 P5: the three image-intake limits whose use sites moved to the
runtime policy and had no test that CHANGES the policy: the file count, the file
ceiling and the body deadline. Each test lowers one field of the policy and sees the
next request follow it; put the setting (or a literal) back at the use site and it
goes RED. (The request ceiling and the places are probed in
``test_request_limits_policy.py``.)

Named ``test_image_ingest*`` so that the image-test seams (pilot policy, scanner
readiness, in-memory store) apply.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest

from audittrace.image_request_gate import ImageRequestGate
from audittrace.services.request_limits import policy
from audittrace.services.request_limits.effective import EffectiveLimits
from audittrace.services.request_limits.value import DEFAULTS
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import PATH, UPLOAD_SCOPE, USER, png


@pytest.fixture(autouse=True)
def _nothing_held() -> Iterator[None]:
    policy.HELD.reset()
    policy.READER.reset()
    yield
    policy.HELD.reset()
    policy.READER.reset()


def _lower(monkeypatch: pytest.MonkeyPatch, **fields: int) -> None:
    """A valid stored policy that differs from the defaults in ``fields`` only."""
    stored = EffectiveLimits(dataclasses.replace(DEFAULTS, **fields), "valid", "a" * 64)

    async def current() -> EffectiveLimits:
        return policy.HELD.apply(stored)

    monkeypatch.setattr(policy, "current", current)


def _post(client: Any, files: int) -> Any:
    parts = [("files", (f"{i}.png", png(), "image/png")) for i in range(files)]
    with identity(USER, UPLOAD_SCOPE):
        return client.post(PATH, files=parts, headers=bearer(USER))


def test_the_file_count_follows_the_policy(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _post(client, 2).status_code == 202, "control: two files are fine"
    _lower(monkeypatch, image_max_files=1)
    refused = _post(client, 2)
    assert refused.status_code == 413
    assert refused.json()["code"] == "image_too_many_files"
    assert _post(client, 1).status_code == 202


def test_the_file_ceiling_follows_the_policy(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _post(client, 1).json()["items"][0]["code"] is None, "control"
    _lower(monkeypatch, image_file_max_bytes=len(png()) - 1)
    answer = _post(client, 1)
    assert answer.status_code == 422, answer.text
    assert [i["code"] for i in answer.json()["items"]] == ["image_too_large"]


def test_the_body_deadline_follows_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadline of 0 s is a lowered policy no test has to wait for: a body that
    never arrives is answered 408 at once. The default is 300 s, so with the setting
    (or a literal) back at the use site the request hangs and the guard times out."""
    _lower(monkeypatch, image_body_timeout_seconds=0)
    statuses: list[int] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await receive()

    async def never() -> dict[str, Any]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    async def scenario() -> None:
        await policy.current()
        scope = {"type": "http", "method": "POST", "path": PATH, "headers": []}
        await ImageRequestGate().serve(app, scope, never, send)

    asyncio.run(asyncio.wait_for(scenario(), 30))
    assert statuses == [408]
