"""B6 WEB-SEARCH-AUDITED -- the BFF's ``POST /v1/web/search`` (RED at base).

The evidence proxy's pattern: validate the inbound token, pre-check the caller's own scope,
exchange for EXACTLY ``audittrace:web_search`` from the dedicated audience, then proxy the body
unchanged to the memory server's ``/v1/web/search`` with the console ids.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from jose import jwt

from bff.app import create_app, get_http_client
from bff.chat_scopes import OIDC_PROTOCOL_SCOPES
from bff.config import Settings, get_settings
from tests.bff.conftest import TEST_ISSUER, TEST_JWK, TEST_PRIVATE_PEM, make_token
from tests.bff.test_app import (
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _settings,
)

SEARCH_URL = f"{ORCHESTRATOR_BASE}/v1/web/search"
RECORD_URL = f"{ORCHESTRATOR_BASE}/interactions/refusals"
BODY = b'{"query":"programme culturel Lavaux"}'
ANSWER = b'{"contract":"audittrace.web_search.v1","interaction_id":7}'
SCOPE = "audittrace:web_search"


class World:
    def __init__(self) -> None:
        self.exchange_forms: list[dict[str, list[str]]] = []
        self.search_requests: list[httpx.Request] = []
        self.records: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            form = parse_qs(request.read().decode())
            self.exchange_forms.append(form)
            now = int(time.time())
            claims = {
                "iss": TEST_ISSUER,
                "sub": jwt.get_unverified_claims(form["subject_token"][0])["sub"],
                "aud": "audittrace-server",
                "scope": form["scope"][0],
                "iat": now,
                "exp": now + 300,
            }
            return httpx.Response(
                200,
                json={
                    "access_token": jwt.encode(
                        claims, TEST_PRIVATE_PEM, algorithm="RS256"
                    )
                },
            )
        if url == SEARCH_URL:
            self.search_requests.append(request)
            return httpx.Response(
                200, content=ANSWER, headers={"content-type": "application/json"}
            )
        if url == RECORD_URL:
            self.records.append(request)
            return httpx.Response(201, json={"recorded": True})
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


def _post(client: TestClient, scopes: tuple[str, ...] | None, **headers: str) -> Any:
    sent = {
        "Content-Type": "application/json",
        "X-Session-Id": "console-session-7",
        "X-AuditTrace-Message-Id": "00000000-0000-4000-8000-00000000000b",
        **headers,
    }
    if scopes is not None:
        sent["Authorization"] = "Bearer " + make_token(
            sub="alice", extra_claims={"scope": " ".join(scopes)}
        )
    return client.post("/v1/web/search", content=BODY, headers=sent)


def test_the_scope_module_is_exactly_the_search_scope() -> None:
    scopes = importlib.import_module("bff.web_search_scopes")
    assert scopes.WEB_SEARCH_SCOPES == (SCOPE,)
    assert scopes.WEB_SEARCH_SCOPE_STRING == SCOPE
    assert scopes.WEB_SEARCH_SCOPE_CEILING == frozenset({SCOPE}) | OIDC_PROTOCOL_SCOPES


def test_no_token_is_exactly_401(world: tuple[TestClient, World]) -> None:
    client, state = world
    response = _post(client, None)
    assert response.status_code == 401
    assert state.exchange_forms == [] and state.search_requests == []


@pytest.mark.parametrize(
    "held",
    [
        ("audittrace:query",),
        ("audittrace:query", "audittrace:context", "memory:conversational:read-own"),
        ("audittrace:audit",),
        (),
    ],
)
def test_a_caller_without_the_scope_is_exactly_403_before_any_exchange(
    world: tuple[TestClient, World], held: tuple[str, ...]
) -> None:
    client, state = world
    response = _post(client, held)
    assert response.status_code == 403
    error = response.json()["error"]
    assert (error["code"], error["missing_scopes"]) == ("insufficient_scope", [SCOPE])
    assert (
        "cannot search the web" in error["message"] and "chat" not in error["message"]
    )
    assert (
        response.headers["www-authenticate"]
        == f'Bearer error="insufficient_scope", scope="{SCOPE}"'
    )
    assert state.exchange_forms == [] and state.search_requests == []


def test_the_exchange_asks_for_exactly_the_search_scope_from_its_audience(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    response = _post(client, ("audittrace:query", SCOPE))
    assert response.status_code == 200 and response.content == ANSWER
    form = state.exchange_forms[0]
    assert form["scope"] == [SCOPE]
    assert (
        form["audience"]
        == [_enabled().web_search_exchange_audience]
        == ["audittrace-librechat-search"]
    )


def test_the_memory_server_receives_the_exchanged_token_the_body_and_the_console_ids(
    world: tuple[TestClient, World],
) -> None:
    client, state = world
    assert _post(client, (SCOPE,)).status_code == 200
    sent = state.search_requests[0]
    claims = jwt.get_unverified_claims(sent.headers["authorization"].split(" ", 1)[1])
    assert (claims["aud"], claims["scope"]) == ("audittrace-server", SCOPE)
    assert sent.read() == BODY
    assert sent.headers["x-session-id"] == "console-session-7"
    assert (
        sent.headers["x-audittrace-message-id"]
        == "00000000-0000-4000-8000-00000000000b"
    )


def test_a_refusal_is_recorded_under_its_own_route_name(
    world: tuple[TestClient, World],
) -> None:
    import json

    client, state = world
    assert _post(client, ("audittrace:query",)).status_code == 403
    assert len(state.records) == 1
    assert json.loads(state.records[0].read())["route"] == "web_search"
