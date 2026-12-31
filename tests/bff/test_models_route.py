"""I3 WU-C3: the BFF's ``GET /v1/models``, the chat route's pattern on a read.

Validate the inbound token, pre-check the caller's scopes, exchange for the chat scopes
from the chat audience, proxy the memory server's answer byte for byte. No refusal record:
a listing is not an interaction.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from jose import jwt

from bff.app import create_app, get_http_client
from bff.chat_scopes import CHAT_SCOPE_STRING, CHAT_SCOPES
from bff.config import Settings, get_settings
from tests.bff.conftest import TEST_ISSUER, TEST_JWK, TEST_PRIVATE_PEM, make_token
from tests.bff.test_app import (
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _settings,
)

MODELS_URL = f"{ORCHESTRATOR_BASE}/v1/models"
ANSWER = b'{"object": "list",  "data": [ {"id":"qwen","default":true} ]}'


class World:
    def __init__(self) -> None:
        self.exchange_forms: list[dict[str, list[str]]] = []
        self.requests: list[httpx.Request] = []
        self.records: list[httpx.Request] = []
        self.status = 200
        self.exchange_status = 200
        self.fail: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            form = parse_qs(request.read().decode())
            self.exchange_forms.append(form)
            if self.exchange_status != 200:
                return httpx.Response(self.exchange_status, json={"error": "x"})
            now = int(time.time())
            claims = {
                "iss": TEST_ISSUER,
                "sub": jwt.get_unverified_claims(form["subject_token"][0])["sub"],
                "scope": form["scope"][0],
                "iat": now,
                "exp": now + 300,
            }
            token = jwt.encode(claims, TEST_PRIVATE_PEM, algorithm="RS256")
            return httpx.Response(200, json={"access_token": token})
        if url == MODELS_URL:
            if self.fail is not None:
                raise self.fail
            self.requests.append(request)
            return httpx.Response(
                self.status,
                content=ANSWER,
                headers={"content-type": "application/json"},
            )
        self.records.append(request)
        raise AssertionError(f"unexpected upstream call: {url}")


def _enabled() -> Settings:
    return _settings().model_copy(
        update={"refusal_record_enabled": True, "jwks_cache_ttl_seconds": 0}
    )


@pytest.fixture
def world() -> Iterator[tuple[TestClient, World]]:
    state = World()
    app = create_app()
    app.dependency_overrides[get_settings] = _enabled
    with contextlib.ExitStack() as stack:
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(state.handler))
        stack.callback(lambda: asyncio.run(upstream.aclose()))
        app.dependency_overrides[get_http_client] = lambda: upstream
        yield stack.enter_context(TestClient(app, raise_server_exceptions=False)), state


def _inbound(scopes: tuple[str, ...] = CHAT_SCOPES) -> str:
    return make_token(sub="alice", extra_claims={"scope": " ".join(scopes)})


def _get(client: TestClient, token: str | None, path: str = "/v1/models") -> Any:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return client.get(path, headers=headers)


def test_bff_models_proxies_body_unchanged(world: tuple[TestClient, World]) -> None:
    client, state = world
    response = _get(client, _inbound())
    assert response.status_code == 200
    assert response.content == ANSWER
    (sent,) = state.requests
    assert (sent.method, str(sent.url)) == ("GET", MODELS_URL)
    assert sent.headers["x-source"] == _enabled().proxy_source_label
    assert response.headers["content-type"] == "application/json"


def test_bff_models_without_token_is_refused(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    response = _get(client, None)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_token"
    assert state.requests == [] and state.exchange_forms == []


def test_bff_models_with_a_bad_token_is_401(world: tuple[TestClient, World]) -> None:
    client, state = world
    response = _get(client, "not-a-jwt")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"
    assert state.requests == []


def test_bff_models_sends_exchanged_token_not_inbound(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    inbound = _inbound()
    assert _get(client, inbound).status_code == 200
    (form,) = state.exchange_forms
    assert set(form["scope"][0].split()) - {"openid"} == set(CHAT_SCOPE_STRING.split())
    assert form["audience"] == [_enabled().chat_exchange_audience]
    sent = state.requests[0].headers["authorization"].removeprefix("Bearer ")
    assert sent != inbound
    assert jwt.get_unverified_claims(sent)["scope"] == form["scope"][0]


def test_a_caller_without_the_chat_scopes_is_403_before_the_exchange(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    response = _get(client, _inbound(("audittrace:query",)))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "insufficient_scope"
    assert state.exchange_forms == [] and state.requests == []
    assert state.records == []  # a listing is never recorded as a refused turn


def test_a_refused_exchange_is_502(world: tuple[TestClient, World]) -> None:
    client, state = world
    state.exchange_status = 403
    response = _get(client, _inbound())
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "token_exchange_refused"
    assert state.requests == []


def test_an_unreachable_memory_server_is_502(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    state.fail = httpx.ConnectError("down")
    response = _get(client, _inbound())
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"


def test_the_memory_servers_own_status_is_relayed(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    state.status = 503
    response = _get(client, _inbound())
    assert response.status_code == 503
    assert response.content == ANSWER


def test_an_unforeseen_defect_is_the_fixed_500(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    state.fail = RuntimeError("secret detail")
    response = _get(client, _inbound())
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret detail" not in response.text


def test_the_callers_query_string_is_not_forwarded(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    assert _get(client, _inbound(), "/v1/models?model=mistral").status_code == 200
    assert state.requests[0].url.query == b""
