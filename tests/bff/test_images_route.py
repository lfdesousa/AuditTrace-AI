"""IMAGES-AUDITED W-IMG-1b -- the BFF's ``POST /v1/images/generations``.

The route is the chat route's twin (same inbound validation, same caller pre-check, same
exchange of the SIX chat scopes: the operator's decision of 2026-12-01, option (a)), proxied
byte-identical to the memory server's audited image route. Every case goes through the real
route (``create_app()`` + ``TestClient``); ``httpx.MockTransport`` plays Keycloak, the
memory server (images and the refusal record). Statuses, headers and bodies are asserted by
EQUALITY.

* AC-B1a no token -> 401 exact; AC-B1b ONE parametrised test over ``CHAT_SCOPES`` (6 cases):
  403 exact, the body names exactly the missing scope, the message has no "chat", the
  recorder posts ``route == "images"``; AC-B1c an exchange failure -> the chat route's mapped
  status; AC-B1d the memory server receives the EXCHANGED token (aud
  ``audittrace-server``), never the inbound one; AC-B1e ``X-AuditTrace-Message-Id`` and
  ``X-Session-Id`` are forwarded.
* AC-C2b the chat route is byte-equal to the capture taken at the base commit
  (``tests/fixtures/bff_chat_refusals_before_images.json``); AC-C2c over EVERY
  ``ChatRefusal`` of the catalogue and the last resort (gate r3 O5); AC-C2d a recorder that
  answers 422 changes nothing but one WARNING; AC-C3 the exchange is the chat exchange; AC-C7d
  the evidence proxy relays a ``rows`` document byte for byte.

Neuters (each alone): B1b-N1 restore the literal ``"chat"`` in ``refusal_record.send`` ->
``test_a_missing_scope_...`` RED; C2b-N1 default the 403 wording to the image text ->
``test_the_chat_route_is_byte_equal_to_the_base_capture`` RED; C2c-N1 delete one entry of
``IMAGE_MESSAGES`` -> ``test_every_refusal_has_an_image_wording`` RED; C3-N1
``requested_scope="audittrace:query"`` -> ``test_the_exchange_is_the_chat_exchange`` RED;
B1d-N1 forward the inbound token -> ``test_the_memory_server_receives_the_exchanged_token``
RED; B1e-N1 drop the message-id header -> ``test_the_console_ids_are_forwarded`` RED.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from jose import jwt

from bff import chat_refusals, refusal_record
from bff.app import create_app, get_http_client
from bff.chat_caller_scope import insufficient_scope_response
from bff.chat_refusal import ChatRefusal
from bff.chat_scopes import (
    CHAT_SCOPE_CEILING,
    CHAT_SCOPE_STRING,
    CHAT_SCOPES,
    OIDC_PROTOCOL_SCOPES,
)
from bff.config import Settings, get_settings
from bff.images_refusals import IMAGE_MESSAGES, for_route
from tests.bff.conftest import TEST_ISSUER, TEST_JWK, TEST_PRIVATE_PEM, make_token
from tests.bff.test_app import (
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _settings,
)

IMAGES_URL = f"{ORCHESTRATOR_BASE}/v1/images/generations"
RECORD_URL = f"{ORCHESTRATOR_BASE}/interactions/refusals"
BODY = b'{"model":"flux","prompt":"a lighthouse","n":1}'
IMAGE_RESPONSE = b'{"created":1,"data":[{"b64_json":"AAAA","revised_prompt":""}]}'
SESSION = "console-session-7"
MESSAGE = "00000000-0000-4000-8000-00000000000b"
INBOUND_TRACE = "0af7651916cd43dd8448eb211c80319c"
BASELINE = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "bff_chat_refusals_before_images.json"
    ).read_text()
)

Respond = Callable[[httpx.Request], httpx.Response]


class World:
    """Keycloak (JWKS + token endpoint), the memory server's image route and its refusal
    record, behind one ``MockTransport``."""

    def __init__(self) -> None:
        self.exchange: Respond | None = None
        self.jwks: Respond | None = None
        self.images: Respond | None = None
        self.record_answer: Respond | None = None
        self.exchange_forms: list[dict[str, list[str]]] = []
        self.image_requests: list[httpx.Request] = []
        self.records: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            if self.jwks is not None:
                return self.jwks(request)
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            self.exchange_forms.append(parse_qs(request.read().decode()))
            if self.exchange is not None:
                return self.exchange(request)
            return self._mint(request)
        if url == IMAGES_URL:
            self.image_requests.append(request)
            if self.images is not None:
                return self.images(request)
            return httpx.Response(
                200,
                content=IMAGE_RESPONSE,
                headers={"content-type": "application/json"},
            )
        if url == RECORD_URL:
            self.records.append(request)
            if self.record_answer is not None:
                return self.record_answer(request)
            return httpx.Response(201, json={"recorded": True})
        raise AssertionError(f"unexpected upstream call: {url}")

    def _mint(self, request: httpx.Request) -> httpx.Response:
        form = self.exchange_forms[-1]
        now = int(time.time())
        token = jwt.encode(
            {
                "iss": TEST_ISSUER,
                "sub": jwt.get_unverified_claims(form["subject_token"][0])["sub"],
                "aud": "audittrace-server",
                "scope": form["scope"][0],
                "iat": now,
                "exp": now + 300,
            },
            TEST_PRIVATE_PEM,
            algorithm="RS256",
        )
        return httpx.Response(200, json={"access_token": token})


def _enabled() -> Settings:
    return _settings().model_copy(
        update={"refusal_record_enabled": True, "jwks_cache_ttl_seconds": 0}
    )


@pytest.fixture(autouse=True)
def _fresh_rate_state() -> None:
    refusal_record.reset_rate_state_for_tests()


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


def _token(scopes: tuple[str, ...] | None = None, sub: str = "alice", **kw: Any) -> str:
    held = CHAT_SCOPES if scopes is None else scopes
    return make_token(sub=sub, extra_claims={"scope": " ".join(held)}, **kw)


def _post(
    client: TestClient, bearer: str | None, body: bytes = BODY, **headers: str
) -> Any:
    sent = {
        "Content-Type": "application/json",
        "traceparent": f"00-{INBOUND_TRACE}-b7ad6b7169203331-01",
        "X-Session-Id": SESSION,
        **headers,
    }
    if bearer is not None:
        sent["Authorization"] = f"Bearer {bearer}"
    return client.post("/v1/images/generations", content=body, headers=sent)


def _kc(status: int, error: str) -> Respond:
    return lambda _r: httpx.Response(status, json={"error": error})


def _raises(exc: Exception) -> Respond:
    def respond(_request: httpx.Request) -> httpx.Response:
        raise exc

    return respond


def _body_of(refusal: ChatRefusal) -> dict[str, Any]:
    return for_route(refusal, "images").body()


def _catalogue() -> dict[str, ChatRefusal]:
    """EVERY ``ChatRefusal`` of ``bff.chat_refusals``, enumerated from the module (the
    seven constants are module attributes: there is no single catalogue object)."""
    found = {
        name: value
        for name, value in vars(chat_refusals).items()
        if isinstance(value, ChatRefusal)
    }
    assert len(found) == 7, sorted(found)
    return found


class TestACB1aNoToken:
    @pytest.mark.parametrize("bearer", [None, "not-a-jwt"], ids=["missing", "invalid"])
    def test_no_valid_token_is_a_401_and_nothing_downstream(
        self, world: tuple[TestClient, World], bearer: str | None
    ) -> None:
        client, state = world
        response = _post(client, bearer)
        refusal = (
            chat_refusals.MISSING_TOKEN
            if bearer is None
            else chat_refusals.INVALID_TOKEN
        )
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == refusal.challenge
        assert response.json() == _body_of(refusal)
        assert state.exchange_forms == [] and state.image_requests == []
        assert state.records == [], "nobody verified the caller: nothing to record"


class TestACB1bAMissingScope:
    @pytest.mark.parametrize("missing", CHAT_SCOPES)
    def test_a_missing_scope_is_a_403_that_names_it_and_is_recorded_as_images(
        self, world: tuple[TestClient, World], missing: str
    ) -> None:
        client, state = world
        held = tuple(s for s in CHAT_SCOPES if s != missing)
        bearer = _token(held)
        response = _post(client, bearer)
        assert response.status_code == 403
        error = response.json()["error"]
        assert error["code"] == "insufficient_scope"
        assert error["missing_scopes"] == [missing]
        assert f"'{missing}'" in error["message"]
        assert error["message"].startswith("This sign-in cannot generate images:")
        assert "chat" not in error["message"].lower()
        assert response.headers["www-authenticate"].startswith(
            'Bearer error="insufficient_scope", scope="'
        )
        assert state.exchange_forms == [] and state.image_requests == []
        (record,) = state.records
        assert json.loads(record.content) == {
            "route": "images",
            "code": "insufficient_scope",
            "http_status": 403,
            "subject_token": bearer,
            "session_id": SESSION,
            "inbound_trace_id": INBOUND_TRACE,
        }


class TestACB1cExchangeFailures:
    @pytest.mark.parametrize(
        ("respond", "status", "refusal"),
        [
            (_kc(403, "access_denied"), 502, chat_refusals.TOKEN_EXCHANGE_REFUSED),
            (_kc(400, "invalid_token"), 401, chat_refusals.INVALID_TOKEN),
            (
                _raises(httpx.ConnectError("refused")),
                502,
                chat_refusals.AUTH_SERVICE_UNAVAILABLE,
            ),
            (
                lambda _r: httpx.Response(200, json=[]),
                502,
                chat_refusals.TOKEN_EXCHANGE_INVALID,
            ),
        ],
        ids=["refused", "subject_refused", "unavailable", "invalid"],
    )
    def test_the_chat_routes_mapped_status_and_a_record(
        self,
        world: tuple[TestClient, World],
        respond: Respond,
        status: int,
        refusal: ChatRefusal,
    ) -> None:
        client, state = world
        state.exchange = respond
        bearer = _token()
        response = _post(client, bearer)
        assert response.status_code == status
        assert response.json() == _body_of(refusal)
        assert "chat" not in response.json()["error"]["message"].lower()
        assert state.image_requests == []
        (record,) = state.records
        sent = json.loads(record.content)
        assert (sent["route"], sent["code"], sent["http_status"]) == (
            "images",
            refusal.code,
            status,
        )


class TestACB1dTheExchangedToken:
    def test_the_memory_server_receives_the_exchanged_token(
        self, world: tuple[TestClient, World]
    ) -> None:
        client, state = world
        inbound = _token()
        response = _post(client, inbound)
        assert response.status_code == 200
        assert response.content == IMAGE_RESPONSE  # byte-identical relay
        (request,) = state.image_requests
        assert request.content == BODY  # byte-identical request
        presented = request.headers["authorization"].removeprefix("Bearer ")
        assert presented != inbound
        claims = jwt.get_unverified_claims(presented)
        assert claims["aud"] == "audittrace-server"
        assert claims["sub"] == "alice"
        assert inbound not in repr(request.headers.items())
        assert request.headers["x-source"] == "librechat"


class TestACB1eConsoleIds:
    def test_the_console_ids_are_forwarded(
        self, world: tuple[TestClient, World]
    ) -> None:
        client, state = world
        _post(client, _token(), **{"X-AuditTrace-Message-Id": MESSAGE})
        (request,) = state.image_requests
        assert request.headers["x-audittrace-message-id"] == MESSAGE
        assert request.headers["x-session-id"] == SESSION

    def test_a_blank_id_is_not_forwarded(self, world: tuple[TestClient, World]) -> None:
        client, state = world
        _post(client, _token(), **{"X-AuditTrace-Message-Id": "  "})
        assert "x-audittrace-message-id" not in state.image_requests[0].headers

    def test_a_refusal_record_carries_the_message_id(
        self, world: tuple[TestClient, World]
    ) -> None:
        client, state = world
        _post(client, _token(CHAT_SCOPES[1:]), **{"X-AuditTrace-Message-Id": MESSAGE})
        assert json.loads(state.records[0].content)["client_message_id"] == MESSAGE


class TestACC2bTheChatRouteIsUnchanged:
    def test_the_chat_route_is_byte_equal_to_the_base_capture(self) -> None:
        """The capture at e5e4d247 (before this change): every chat refusal answer
        (status, headers, body bytes) and the insufficient-scope 403."""
        for name, value in _catalogue().items():
            r = value.response()
            assert {
                "status": r.status_code,
                "headers": [list(h) for h in sorted(r.headers.items())],
                "body": bytes(r.body).decode(),
            } == BASELINE["refusals"][name], name
        assert set(BASELINE["refusals"]) == set(_catalogue())
        r = insufficient_scope_response(
            "alice", ["audittrace:query", "memory:episodic:read"], route="chat"
        )
        assert {
            "status": r.status_code,
            "headers": [list(h) for h in sorted(r.headers.items())],
            "body": bytes(r.body).decode(),
        } == BASELINE["insufficient_scope"]

    @pytest.mark.parametrize("index", [0, 1])
    async def test_the_recorders_post_body_is_byte_equal_to_the_base_capture(
        self, index: int
    ) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(201)

        settings = Settings(
            exchange_client_secret="x",  # noqa: S106 - a test fake
            orchestrator_base_url="http://memory.test",
            proxy_source_label="librechat",
        )
        headers = [
            {
                "x-session-id": "sess-1",
                "traceparent": f"00-{INBOUND_TRACE}-b7ad6b7169203331-01",
                "x-audittrace-message-id": "m-1",
            },
            {},
        ][index]
        code, status = [("insufficient_scope", 403), ("token_exchange_refused", 502)][
            index
        ]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await refusal_record.send(
                client,
                settings,
                "SUBJECT-TOKEN",
                headers,
                route="chat",
                code=code,
                status=status,
            )
        expected = BASELINE["recorder"][index]
        assert sent[0].content.decode() == expected["body"]
        assert str(sent[0].url) == expected["url"]

    def test_the_chat_wording_is_never_the_default_of_the_image_route(self) -> None:
        for refusal in _catalogue().values():
            assert for_route(refusal, "chat") is refusal
            assert for_route(refusal, "images").message == IMAGE_MESSAGES[refusal.code]


class TestTheRouteIsNeverDefaulted:
    """ADDENDUM-2 section 3: ``route`` has NO default, so a route that forgets it fails at
    its first call (``TypeError``) instead of recording or wording itself as chat."""

    async def test_send_requires_a_route(self) -> None:
        settings = Settings(exchange_client_secret="x")  # noqa: S106 - a test fake
        async with httpx.AsyncClient() as client:
            with pytest.raises(TypeError, match="route"):
                await refusal_record.send(  # type: ignore[call-arg]
                    client, settings, "t", {}, code="insufficient_scope", status=403
                )

    def test_arm_requires_a_route(self) -> None:
        with pytest.raises(TypeError, match="route"):
            refusal_record.arm(object(), object(), object(), "t", "alice")  # type: ignore[arg-type, call-arg]

    def test_refuse_requires_a_route(self) -> None:
        """B5: ``refuse`` had a default of ``chat``, so a forgotten route on the image path
        answered in chat wording. Neuter: put the default back -> RED."""
        with pytest.raises(TypeError, match="route"):
            chat_refusals.refuse(  # type: ignore[call-arg]
                chat_refusals.UPSTREAM_UNAVAILABLE, {}, sub=None, cause="x"
            )

    def test_the_403_requires_a_route(self) -> None:
        with pytest.raises(TypeError, match="route"):
            insufficient_scope_response("alice", ["audittrace:query"])  # type: ignore[call-arg]


class TestACC2cEveryRefusalOnTheImageRoute:
    def test_every_refusal_has_an_image_wording(self) -> None:
        assert set(IMAGE_MESSAGES) == {r.code for r in _catalogue().values()}

    @pytest.mark.parametrize("name", sorted(_catalogue()))
    def test_same_code_status_type_challenge_and_no_chat_in_the_message(
        self, name: str
    ) -> None:
        chat = _catalogue()[name]
        image = for_route(chat, "images")
        assert (image.code, image.status, image.error_type, image.challenge) == (
            chat.code,
            chat.status,
            chat.error_type,
            chat.challenge,
        )
        assert "chat" not in image.message.lower()
        assert image.message.strip() != ""

    def test_a_refusal_without_an_image_wording_fails_closed(self) -> None:
        orphan = ChatRefusal(500, "a_new_code", "api_error", "Chat is broken.")
        with pytest.raises(KeyError):
            for_route(orphan, "images")

    def test_each_refusal_is_reachable_through_the_route_and_has_no_chat(
        self, world: tuple[TestClient, World], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every code of the catalogue, driven through the real route; the last resort
        (500 ``internal_error``, reached by an exception, not by a lookup) included."""
        client, state = world
        reached: dict[str, dict[str, Any]] = {}

        def run(
            label: str, bearer: str | None, arrange: Callable[[], None] | None = None
        ) -> None:
            state.exchange = None
            state.images = None
            if arrange:
                arrange()
            response = _post(client, bearer)
            reached[label] = response.json()["error"]

        run("missing_token", None)
        run("invalid_token", "not-a-jwt")
        run(
            "auth_service_unavailable",
            _token(),
            lambda: setattr(state, "exchange", _raises(httpx.ConnectError("x"))),
        )
        run(
            "token_exchange_refused",
            _token(),
            lambda: setattr(state, "exchange", _kc(403, "access_denied")),
        )
        run(
            "token_exchange_invalid",
            _token(),
            lambda: setattr(state, "exchange", lambda _r: httpx.Response(200, json=[])),
        )
        run(
            "upstream_unavailable",
            _token(),
            lambda: setattr(state, "images", _raises(httpx.ConnectError("down"))),
        )

        async def boom(*_a: Any, **_k: Any) -> str:
            raise RuntimeError("unforeseen")

        run(
            "internal_error",
            _token(),
            lambda: monkeypatch.setattr("bff.app.exchange_token", boom),
        )
        assert set(reached) == {r.code for r in _catalogue().values()}
        for code, error in reached.items():
            assert error["code"] == code
            assert "chat" not in error["message"].lower(), code
        # the verified ones were recorded as images; the unverified two were not
        recorded = [json.loads(r.content) for r in state.records]
        assert {r["route"] for r in recorded} == {"images"}
        assert {r["code"] for r in recorded} == set(reached) - {
            "missing_token",
            "invalid_token",
        }

    def test_the_inbound_token_seam_names_the_image_route(
        self,
        world: tuple[TestClient, World],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC-C2c over the INBOUND seam (the exchange seam is driven above): the identity
        provider's key set is unreachable, so the caller's token cannot be verified. The
        answer is the image wording and the one event says ``route=images``. Neuter: drop
        ``route="images"`` at the inbound refusal in ``bff/app.py`` -> RED."""
        client, state = world
        state.jwks = lambda _r: httpx.Response(503, json={"error": "down"})
        with caplog.at_level(logging.INFO, logger="bff"):
            response = _post(client, _token())
        assert response.status_code == 502
        error = response.json()["error"]
        assert error["code"] == "auth_service_unavailable"
        assert "chat" not in error["message"].lower()
        assert error["message"].startswith("Image generation")
        events = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("chat.refused")
        ]
        assert len(events) == 1 and " route=images " in events[0]
        assert state.image_requests == []

    def test_the_last_resort_event_names_the_route(
        self,
        world: tuple[TestClient, World],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client, state = world

        async def boom(*_a: Any, **_k: Any) -> str:
            raise RuntimeError("unforeseen")

        monkeypatch.setattr("bff.app.exchange_token", boom)
        with caplog.at_level(logging.INFO, logger="bff"):
            response = _post(client, _token())
        assert response.status_code == 500
        events = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("chat.refused")
        ]
        assert len(events) == 1 and " route=images " in events[0]
        assert json.loads(state.records[0].content)["route"] == "images"


class TestACC2dAFailingRecordChangesNothing:
    def test_a_recorder_that_answers_422_changes_nothing_but_one_warning(
        self, world: tuple[TestClient, World], caplog: pytest.LogCaptureFixture
    ) -> None:
        client, state = world
        state.exchange = _kc(403, "access_denied")
        bearer = _token()
        reference = _post(client, bearer)
        state.record_answer = lambda _r: httpx.Response(422, json={"detail": "x"})
        refusal_record.reset_rate_state_for_tests()
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="bff"):
            response = _post(client, bearer)
        assert (response.status_code, response.content) == (
            reference.status_code,
            reference.content,
        )
        warned = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("chat.refusal_record_failed")
        ]
        assert warned == [
            "chat.refusal_record_failed code=token_exchange_refused outcome=HTTP 422"
        ]
        assert bearer not in caplog.text


class TestACC3TheChatExchange:
    def test_the_exchange_is_the_chat_exchange(
        self, world: tuple[TestClient, World], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, state = world
        calls: list[dict[str, Any]] = []
        from bff import app as app_module

        original = app_module.exchange_token

        async def spy(*args: Any, **kwargs: Any) -> str:
            calls.append(kwargs)
            return await original(*args, **kwargs)

        monkeypatch.setattr("bff.app.exchange_token", spy)
        inbound = _token((*CHAT_SCOPES, "openid", "memory:episodic:write"))
        assert _post(client, inbound).status_code == 200
        (kwargs,) = calls
        assert kwargs["requested_scope"] == CHAT_SCOPE_STRING
        assert kwargs["audience"] == _enabled().chat_exchange_audience
        assert kwargs["scope_ceiling"] == CHAT_SCOPE_CEILING & (
            frozenset((*CHAT_SCOPES, "openid", "memory:episodic:write"))
            | OIDC_PROTOCOL_SCOPES
        )
        form = state.exchange_forms[0]
        assert form["scope"] == [CHAT_SCOPE_STRING]
        assert form["audience"] == [_enabled().chat_exchange_audience]
        assert (
            jwt.get_unverified_claims(
                state.image_requests[0].headers["authorization"].removeprefix("Bearer ")
            )["scope"]
            == CHAT_SCOPE_STRING
        )


class TestACC7dTheEvidenceRelayIsByteForByte:
    def test_a_rows_document_crosses_the_bff_unchanged(
        self, world: tuple[TestClient, World]
    ) -> None:
        client, state = world
        fixture = (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "console_evidence_v4_image_output.json"
        ).read_bytes()
        seen: list[httpx.Request] = []
        base_handler = state.handler

        def with_evidence(request: httpx.Request) -> httpx.Response:
            if str(request.url).startswith(f"{ORCHESTRATOR_BASE}/evidence/"):
                seen.append(request)
                return httpx.Response(
                    200, content=fixture, headers={"content-type": "application/json"}
                )
            return base_handler(request)

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(with_evidence))
        client.app.dependency_overrides[get_http_client] = lambda: upstream  # type: ignore[attr-defined]
        from bff.console_evidence_scopes import EVIDENCE_SCOPES

        bearer = _token((*CHAT_SCOPES, *EVIDENCE_SCOPES))
        response = client.get(
            f"/console/evidence/messages/{MESSAGE}",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        asyncio.run(upstream.aclose())
        assert response.status_code == 200
        assert seen, "control: the memory server was asked"
        assert response.content == fixture
        assert "rows" in json.loads(response.content)
