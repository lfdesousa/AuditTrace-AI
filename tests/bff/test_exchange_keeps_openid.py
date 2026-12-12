"""PILOT-IDLE-SESSION-LOGIN ADDENDUM-1 (WU-B): an exchange whose audience is the LOGIN client keeps ``openid``.

Destination: tests/bff/test_exchange_keeps_openid.py

Measured on Keycloak 24.0.5 (``.kc-measurements.json``): the legacy token exchange rewrites the scope of the
target client's session. With the login client as audience and a scope without ``openid``, the console's next
refresh grant returns no id_token; with ``openid`` in the scope it returns one. The pin is an equality on the
posted form, not a list of scopes that must not be lost.
"""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx

from bff.chat_scopes import CHAT_SCOPE_CEILING, CHAT_SCOPE_STRING
from bff.exchange import exchange_token
from bff.memory_scopes import MEMORY_SCOPE_STRING, MEMORY_SCOPES
from tests.bff.conftest import TEST_JWK, make_token
from tests.bff.test_exchange import _settings
from tests.bff.test_exchange_scope_log import _minted


async def _posted_form(
    requested: str | None, **keywords: object
) -> dict[str, list[str]]:
    """Run one exchange against a double of the token endpoint; return the form the BFF posted."""
    posted: dict[str, list[str]] = {}
    minted = _minted(
        CHAT_SCOPE_STRING if "audience" in keywords else MEMORY_SCOPE_STRING
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/certs"):
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        posted.update(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"access_token": minted})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await exchange_token(
            make_token(sub="alice"),
            "alice",
            _settings(),
            client,
            requested_scope=requested,
            **keywords,
        )  # type: ignore[arg-type]
    return posted


class TestExchangeKeepsOpenid:
    async def test_r21_login_audience_exchange_requests_its_scopes_plus_openid(
        self,
    ) -> None:
        posted = await _posted_form(MEMORY_SCOPE_STRING)
        assert posted["audience"] == [_settings().exchange_audience]
        assert set(posted["scope"][0].split()) == set(MEMORY_SCOPES) | {"openid"}

    async def test_p5_pin_dedicated_audience_exchange_scope_is_unchanged(self) -> None:
        posted = await _posted_form(
            CHAT_SCOPE_STRING,
            audience="audittrace-librechat-chat",
            scope_ceiling=CHAT_SCOPE_CEILING,
        )
        assert posted["scope"] == [CHAT_SCOPE_STRING]

    async def test_p6_pin_no_requested_scope_posts_no_scope_field(self) -> None:
        assert "scope" not in await _posted_form(None)

    async def test_a_scope_already_naming_openid_is_not_duplicated(self) -> None:
        posted = await _posted_form("memory:episodic:read openid")
        assert posted["scope"] == ["memory:episodic:read openid"]

    async def test_an_explicit_empty_audience_is_dedicated_not_login(self) -> None:
        posted = await _posted_form(MEMORY_SCOPE_STRING, audience="")
        assert posted["scope"] == [MEMORY_SCOPE_STRING]
