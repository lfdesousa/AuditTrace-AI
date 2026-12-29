"""IR-1: ``POST /console/images``, the console's image upload through the BFF.

Each test states what breaks it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from bff.app import create_app, get_http_client
from bff.config import get_settings
from bff.console_images_scopes import IMAGE_INGEST_SCOPES
from tests.bff.conftest import TEST_JWK, make_token
from tests.bff.test_console_files import (
    _MULTIPART_BODY,
    _MULTIPART_CONTENT_TYPE,
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _minted_token_for,
    _settings,
)
from tests.bff.test_console_images_streaming import CHUNK, _Call

CEILING = 4096


class _Backend:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.scopes: list[str] = []
        self.keycloak_down = False
        self.orchestrator_down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            self.scopes += parse_qs(request.read().decode())["scope"]
            if self.keycloak_down:
                return httpx.Response(503)
            return httpx.Response(200, json={"access_token": _minted_token_for("a")})
        if url.startswith(ORCHESTRATOR_BASE):
            self.calls.append(request)
            if self.orchestrator_down:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(202, json={"items": []})
        raise AssertionError(f"unexpected upstream call: {url}")


@pytest.fixture
def backend() -> _Backend:
    return _Backend()


@pytest.fixture
def client(backend: _Backend) -> Iterator[TestClient]:
    app = create_app()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(backend.handler))
    app.dependency_overrides[get_settings] = lambda: _settings()
    app.dependency_overrides[get_http_client] = lambda: upstream
    with TestClient(app) as test_client:
        yield test_client


def _post(client: TestClient, path: str = "/console/images", **headers: str) -> Any:
    return client.post(
        path,
        content=_MULTIPART_BODY,
        headers={
            "Authorization": f"Bearer {make_token(sub='a')}",
            "Content-Type": _MULTIPART_CONTENT_TYPE,
            **headers,
        },
    )


def test_the_upload_reaches_the_image_route_private_with_only_the_upload_scope(
    client: TestClient, backend: _Backend
) -> None:
    """Breaks if the scope widens, the query is forwarded or the bytes change."""
    answer = _post(client, "/console/images?tier=corpus")
    assert answer.status_code == 202, answer.text
    assert IMAGE_INGEST_SCOPES == ("memory:upload:write",)
    assert backend.scopes == ["memory:upload:write openid"]
    (call,) = backend.calls
    assert str(call.url) == f"{ORCHESTRATOR_BASE}/memory/images"
    assert call.read() == _MULTIPART_BODY
    assert call.headers["content-type"] == _MULTIPART_CONTENT_TYPE


def test_no_token_reaches_nothing(client: TestClient, backend: _Backend) -> None:
    answer = client.post("/console/images", content=_MULTIPART_BODY)
    assert answer.status_code == 401
    assert backend.scopes == [] and backend.calls == []


@pytest.mark.parametrize("down", ["keycloak_down", "orchestrator_down"])
def test_a_failing_upstream_is_502(
    client: TestClient, backend: _Backend, down: str
) -> None:
    setattr(backend, down, True)
    assert _post(client).status_code == 502


def test_a_body_over_the_image_ceiling_is_413_before_any_upstream_call(
    client: TestClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if ``/console/images`` falls back to the general ceiling."""
    monkeypatch.setattr(
        "bff.body_limit_middleware.get_settings",
        lambda: _settings(console_images_max_body_bytes=CEILING),
    )
    answer = client.post("/console/images", content=b"x" * (CEILING + 1))
    assert answer.status_code == 413
    assert backend.scopes == [] and backend.calls == []


def test_a_streamed_body_over_the_ceiling_with_no_declared_length_is_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the streamed hop passes on more than the ceiling.

    With no ``Content-Length`` the ceiling is met only while the body is going
    through, so the upload to the memory server must never complete.
    """
    monkeypatch.setattr(
        "bff.body_limit_middleware.get_settings",
        lambda: _settings(console_images_max_body_bytes=4 * len(CHUNK)),
    )
    call = _Call(pieces=16, declare_length=False)

    asyncio.run(call.run())

    assert call.status == 413, call.body
    assert call.upstream.completed is False
    assert call.upstream.total == 4 * len(CHUNK)


def test_the_image_ceiling_is_the_servers_request_ceiling() -> None:
    assert _settings().console_images_max_body_bytes == 51_048_576
