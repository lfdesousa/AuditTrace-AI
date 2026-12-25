"""B6 WEB-SEARCH-AUDITED -- the BFF's own refusals on ``POST /v1/web/search``.

``tests/bff/test_web_search_route.py`` pins the scope pre-check, the exchange request, the
relay and the recorded route name. This file pins the rest of the route's catalogue:

* every refusal of ``bff.chat_refusals`` has a web search wording, with the chat code,
  status, type and challenge, and no word of chat in the message (the image route's rule);
* a refusal without a wording fails closed (``KeyError``), never falls back to chat's;
* each failure the route foresees (an invalid token, each exchange failure, an unreachable
  memory server, an unforeseen exception) is answered in that catalogue and RECORDED as
  ``route == "web_search"``.

Neuters (each alone, then restored): make ``for_route`` return the chat object for
``web_search`` -> ``test_every_refusal_has_its_own_wording`` RED; drop a code from
``WEB_SEARCH_MESSAGES`` -> ``test_the_wording_covers_exactly_the_catalogue`` RED; make the
route's exchange failure answer with ``route="chat"`` -> the recorded-route assertions RED.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from jose import jwt

from bff import chat_refusals
from bff.app import create_app, get_http_client
from bff.chat_refusal import ChatRefusal
from bff.chat_scopes import OIDC_PROTOCOL_SCOPES
from bff.config import Settings, get_settings
from bff.images_refusals import for_route
from bff.web_search_refusals import WEB_SEARCH_MESSAGES
from bff.web_search_scopes import WEB_SEARCH_SCOPE_CEILING
from tests.bff.conftest import TEST_ISSUER, TEST_JWK, TEST_PRIVATE_PEM, make_token
from tests.bff.test_app import (
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _settings,
)

SEARCH_URL = f"{ORCHESTRATOR_BASE}/v1/web/search"
RECORD_URL = f"{ORCHESTRATOR_BASE}/interactions/refusals"
SCOPE = "audittrace:web_search"
Respond = Callable[[httpx.Request], httpx.Response]


class Rig:
    """Keycloak and the memory server behind one ``MockTransport``; each leg can be
    replaced by a test."""

    def __init__(self) -> None:
        self.exchange: Respond | None = None
        self.search: Respond | None = None
        self.records: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            if self.exchange is not None:
                return self.exchange(request)
            form = parse_qs(request.read().decode())
            now = int(time.time())
            claims = {
                "iss": TEST_ISSUER,
                "sub": "alice",
                "aud": "audittrace-server",
                "scope": form["scope"][0],
                "iat": now,
                "exp": now + 300,
            }
            token = jwt.encode(claims, TEST_PRIVATE_PEM, algorithm="RS256")
            return httpx.Response(200, json={"access_token": token})
        if url == SEARCH_URL:
            assert self.search is not None, "the search leg was not expected"
            return self.search(request)
        if url == RECORD_URL:
            self.records.append(request)
            return httpx.Response(201, json={"recorded": True})
        raise AssertionError(f"unexpected upstream call: {url}")


def _enabled() -> Settings:
    return _settings().model_copy(
        update={"refusal_record_enabled": True, "jwks_cache_ttl_seconds": 0}
    )


@pytest.fixture
def rig() -> Iterator[tuple[TestClient, Rig]]:
    state = Rig()
    app = create_app()
    app.dependency_overrides[get_settings] = _enabled
    with contextlib.ExitStack() as stack:
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(state.handler))
        stack.callback(lambda: asyncio.run(upstream.aclose()))
        app.dependency_overrides[get_http_client] = lambda: upstream
        yield stack.enter_context(TestClient(app, raise_server_exceptions=False)), state


def _post(client: TestClient, bearer: str | None) -> Any:
    headers = {"Content-Type": "application/json"}
    if bearer is not None:
        headers["Authorization"] = "Bearer " + bearer
    return client.post("/v1/web/search", content=b'{"query":"x"}', headers=headers)


def _token() -> str:
    return make_token(sub="alice", extra_claims={"scope": SCOPE})


def _catalogue() -> dict[str, ChatRefusal]:
    found = {
        name: value
        for name, value in vars(chat_refusals).items()
        if isinstance(value, ChatRefusal)
    }
    assert len(found) == 7, sorted(found)
    return found


def _recorded(rig: Rig) -> dict[str, Any]:
    (record,) = rig.records
    sent: dict[str, Any] = json.loads(record.content)
    return sent


def _kc(status: int, error: str) -> Respond:
    return lambda _r: httpx.Response(status, json={"error": error})


class TestTheWordingCoversTheCatalogue:
    def test_the_wording_covers_exactly_the_catalogue(self) -> None:
        assert set(WEB_SEARCH_MESSAGES) == {r.code for r in _catalogue().values()}

    @pytest.mark.parametrize("name", sorted(_catalogue()))
    def test_every_refusal_has_its_own_wording(self, name: str) -> None:
        chat = _catalogue()[name]
        web = for_route(chat, "web_search")
        assert (web.code, web.status, web.error_type, web.challenge) == (
            chat.code,
            chat.status,
            chat.error_type,
            chat.challenge,
        )
        assert web.message == WEB_SEARCH_MESSAGES[chat.code]
        assert "chat" not in web.message.lower() and "image" not in web.message.lower()
        assert web.message.strip() != ""

    def test_a_refusal_without_a_web_search_wording_fails_closed(self) -> None:
        orphan = ChatRefusal(500, "a_new_code", "api_error", "Chat is broken.")
        with pytest.raises(KeyError):
            for_route(orphan, "web_search")

    def test_the_chat_route_keeps_the_very_object(self) -> None:
        for refusal in _catalogue().values():
            assert for_route(refusal, "chat") is refusal


class TestTheRouteAnswersEachForeseenFailureInItsOwnWording:
    @pytest.mark.parametrize("bearer", [None, "not-a-jwt"], ids=["missing", "invalid"])
    def test_no_valid_token_is_a_401_and_records_nothing(
        self, rig: tuple[TestClient, Rig], bearer: str | None
    ) -> None:
        client, state = rig
        refusal = (
            chat_refusals.MISSING_TOKEN
            if bearer is None
            else chat_refusals.INVALID_TOKEN
        )
        response = _post(client, bearer)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == refusal.challenge
        assert response.json() == for_route(refusal, "web_search").body()
        assert state.records == [], "nobody verified the caller: nothing to record"

    @pytest.mark.parametrize(
        ("respond", "status", "refusal"),
        [
            (_kc(403, "access_denied"), 502, chat_refusals.TOKEN_EXCHANGE_REFUSED),
            (_kc(400, "invalid_token"), 401, chat_refusals.INVALID_TOKEN),
            (
                lambda _r: httpx.Response(200, json=[]),
                502,
                chat_refusals.TOKEN_EXCHANGE_INVALID,
            ),
        ],
        ids=["refused", "subject_refused", "invalid"],
    )
    def test_an_exchange_failure_is_the_catalogues_answer_and_is_recorded(
        self,
        rig: tuple[TestClient, Rig],
        respond: Respond,
        status: int,
        refusal: ChatRefusal,
    ) -> None:
        client, state = rig
        state.exchange = respond
        response = _post(client, _token())
        assert response.status_code == status
        assert response.json() == for_route(refusal, "web_search").body()
        sent = _recorded(state)
        assert (sent["route"], sent["code"], sent["http_status"]) == (
            "web_search",
            refusal.code,
            status,
        )

    def test_an_unreachable_memory_server_is_a_502_and_is_recorded(
        self, rig: tuple[TestClient, Rig]
    ) -> None:
        client, state = rig

        def unreachable(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        state.search = unreachable
        response = _post(client, _token())
        refusal = chat_refusals.UPSTREAM_UNAVAILABLE
        assert response.status_code == 502
        assert response.json() == for_route(refusal, "web_search").body()
        assert _recorded(state)["route"] == "web_search"

    def test_an_unforeseen_exception_is_the_last_resort_in_this_routes_words(
        self, rig: tuple[TestClient, Rig]
    ) -> None:
        client, state = rig

        def explode(_request: httpx.Request) -> httpx.Response:
            raise RuntimeError("not an httpx error")

        state.search = explode
        response = _post(client, _token())
        refusal = chat_refusals.INTERNAL_ERROR
        assert response.status_code == 500
        assert response.json() == for_route(refusal, "web_search").body()
        sent = _recorded(state)
        assert (sent["route"], sent["code"]) == ("web_search", "internal_error")


class TestTheScopeCeiling:
    """The BFF's only check that the token it forwards carries nothing beyond
    ``audittrace:web_search``. Neuters (each alone, restored): ``scope_ceiling=None`` in the
    route -> both tests RED; the ceiling widened with the chat ceiling -> the kwargs test RED."""

    def test_the_exchange_is_called_with_exactly_the_search_ceiling(
        self, rig: tuple[TestClient, Rig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bff.app as app_module

        client, state = rig
        calls: list[dict[str, Any]] = []
        original = app_module.exchange_token

        async def spy(*args: Any, **kwargs: Any) -> str:
            calls.append(kwargs)
            return await original(*args, **kwargs)

        monkeypatch.setattr("bff.app.exchange_token", spy)
        held = (SCOPE, "openid", "memory:episodic:write")
        token = make_token(sub="alice", extra_claims={"scope": " ".join(held)})
        state.search = lambda _r: httpx.Response(200, json={"results": []})
        assert _post(client, token).status_code == 200
        (kwargs,) = calls
        assert kwargs["requested_scope"] == SCOPE
        assert kwargs["scope_ceiling"] == WEB_SEARCH_SCOPE_CEILING & (
            frozenset(held) | OIDC_PROTOCOL_SCOPES
        )
        assert kwargs["scope_ceiling"] == frozenset({SCOPE}) | OIDC_PROTOCOL_SCOPES

    @pytest.mark.parametrize(
        "extra", ["audittrace:query", "audittrace:admin", "memory:episodic:read"]
    )
    def test_a_minted_token_with_an_extra_scope_is_a_502_and_forwards_nothing(
        self, rig: tuple[TestClient, Rig], extra: str
    ) -> None:
        client, state = rig
        searched: list[httpx.Request] = []

        def over_grant(_request: httpx.Request) -> httpx.Response:
            now = int(time.time())
            claims = {
                "iss": TEST_ISSUER,
                "sub": "alice",
                "aud": "audittrace-server",
                "scope": f"{SCOPE} {extra}",
                "iat": now,
                "exp": now + 300,
            }
            token = jwt.encode(claims, TEST_PRIVATE_PEM, algorithm="RS256")
            return httpx.Response(200, json={"access_token": token})

        state.exchange = over_grant
        state.search = lambda r: searched.append(r) or httpx.Response(200, json={})
        # the caller holds the extra scope too: the ceiling, not the caller, refuses it
        token = make_token(sub="alice", extra_claims={"scope": f"{SCOPE} {extra}"})
        response = _post(client, token)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "token_exchange_invalid"
        assert searched == []
