"""PER-ROUTE UPSTREAM KEY -- a malformed SHARED llama key is never put on a request.

A trailing newline, a space or a non-ASCII character in ``AUDITTRACE_LLAMA_API_KEY``
makes the HTTP library raise with the key in the message; that message is stored on
the audit row and returned by the audit route. The shared key therefore follows the
seed rule of ``scripts/setup-vault.sh``, exactly like a route key.

Each test class names the neuter that reddens it:

* S1: drop the shared-key check in ``resolve_chat_route`` -> the path tests.
* S2: check it for the default upstream only -> the same-origin string route test.
* S3: check it when no key would be sent -> the "other routes are served" tests.
* S4: refuse an empty key -> ``test_an_empty_shared_key_sends_no_header``.
* S5: drop the header builder's own check -> ``TestTheHeaderBuilder``.
* S6: put the value in the log line -> the log assertions of the same class.
"""

from __future__ import annotations

import json
import logging
import string
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tests.test_chat_proxy import (
    _FakeAsyncClient,
    _ok_chat_response,
    _patch_async_client,
    _patch_tool_loop_client,
    _SequencedClient,
    _SequencedStreamClient,
    _sse_content_lines,
    _tools_mode_response_text,
)

MARK = "sharedkeyMARKzzzzzzzzzzzzzzzzz"
GOOD = "shared-llama-key-AAAAAAAAAAAAAAAAAAAA"
MALFORMED = {
    "newline": MARK + "\n",
    "space": MARK + " ",
    "leading space": " " + MARK,
    "non-ascii": MARK + "é",
    "too short": "sharedMARKzz",
    "too long": MARK + "k" * 500,
}
EXTERNAL = "https://api.external.invalid/v1"
DEFAULT_URL = "http://llm.test.invalid:11435/v1"
KEY_ENV = "AUDITTRACE_ROUTE_KEY_INFOMANIAK"
ROUTE_KEY = "route-own-key-BBBBBBBBBBBBBBBBBBBBBBB"
ROUTED = "swiss-ai/Apertus-v1.5-70B"
UNROUTED = "qwen3.5-35b"
STREAM_LINES = [
    'data: {"choices":[{"delta":{"content":"Hi"}}]}',
    "",
    "data: [DONE]",
    "",
]
CHAT_PATHS = [
    ("inject", False),
    ("inject", True),
    ("tools", False),
    ("tools", True),
]


@pytest.fixture
def _configure(monkeypatch):
    """Set the shared key (and routes, mode); the settings cache is cleared."""
    from audittrace import config as config_mod

    def configure(shared: str, routes: dict | None = None, mode: str = "inject"):
        config_mod.get_settings.cache_clear()
        monkeypatch.setenv("AUDITTRACE_LLAMA_API_KEY", shared)
        monkeypatch.setenv("AUDITTRACE_LLAMA_URL", DEFAULT_URL)
        monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", mode)
        monkeypatch.setenv(KEY_ENV, ROUTE_KEY)
        monkeypatch.setenv("AUDITTRACE_MODEL_ROUTES", json.dumps(routes or {}))

    yield configure
    config_mod.get_settings.cache_clear()


def _body(model: str, stream: bool) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": "Hi"}]}
    return {**body, "stream": True} if stream else {**body, "project": "AuditTrace"}


def _assert_refused_cleanly(client, caplog, mode: str, stream: bool, model: str):
    persist = AsyncMock(return_value=1)
    with (
        caplog.at_level(logging.DEBUG),
        patch("audittrace.routes.chat._persist_interaction", persist),
        _patch_tool_loop_client(_FakeAsyncClient()) as loop_ctor,
        _patch_async_client(_FakeAsyncClient()) as ctor,
    ):
        r = client.post("/v1/chat/completions", json=_body(model, stream))
    assert r.status_code == 501, r.text
    assert r.json()["error"]["code"] == "model_route_not_configured"
    assert ctor.call_count == 0 and loop_ctor.call_count == 0
    assert persist.await_count == 1
    assert persist.await_args.kwargs["failure_class"] == "request_refused"
    assert "model_route_not_configured" in caplog.text
    for text in (repr(persist.await_args_list), caplog.text, r.text):
        assert "MARK" not in text
    return persist.await_args.kwargs


class TestAMalformedSharedKeyRefusesEveryChatPath:
    """S1: neuter = the shared key is not checked."""

    @pytest.mark.parametrize(("mode", "stream"), CHAT_PATHS)
    @pytest.mark.parametrize("kind", sorted(MALFORMED))
    def test_default_upstream(self, client, _configure, caplog, kind, mode, stream):
        _configure(MALFORMED[kind], mode=mode)
        row = _assert_refused_cleanly(client, caplog, mode, stream, UNROUTED)
        assert "route 'default'" in row["error_detail"]

    @pytest.mark.parametrize(("mode", "stream"), CHAT_PATHS)
    def test_same_origin_string_route(self, client, _configure, caplog, mode, stream):
        """S2: that route sends the shared key too."""
        _configure(MALFORMED["newline"], {"swiss-ai/apertus": DEFAULT_URL}, mode)
        row = _assert_refused_cleanly(client, caplog, mode, stream, ROUTED)
        assert "route 'swiss-ai/apertus'" in row["error_detail"]

    @pytest.mark.parametrize("params", [{}, {"model": UNROUTED}])
    @pytest.mark.parametrize("kind", sorted(MALFORMED))
    def test_the_model_listing(self, client, _configure, caplog, kind, params):
        _configure(MALFORMED[kind])
        persist = AsyncMock(return_value=1)
        with (
            caplog.at_level(logging.DEBUG),
            patch("audittrace.routes.chat._persist_interaction", persist),
            _patch_async_client(_FakeAsyncClient()) as ctor,
        ):
            r = client.get("/v1/models", params=params)
        assert r.status_code == 501
        assert r.json()["error"]["code"] == "model_route_not_configured"
        assert ctor.call_count == 0 and persist.await_count == 0
        assert "MARK" not in caplog.text and "MARK" not in r.text


class TestARouteThatDoesNotSendTheSharedKeyIsServed:
    """S3: neuter = a malformed shared key refuses routes that never send it."""

    @pytest.mark.parametrize(
        ("route", "headers"),
        [
            (EXTERNAL, {}),
            (
                {"base_url": EXTERNAL, "api_key_env": KEY_ENV},
                {"Authorization": f"Bearer {ROUTE_KEY}"},
            ),
            ({"base_url": DEFAULT_URL}, {}),
        ],
    )
    def test_served(self, client, _configure, route, headers):
        _configure(MALFORMED["newline"], {"swiss-ai/apertus": route})
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(ROUTED, False))
        assert r.status_code == 200, r.text
        assert ctor.call_args.kwargs.get("headers") == headers


class TestEveryKeyTheSeedAcceptsIsSent:
    @pytest.mark.parametrize(
        "key",
        [
            "k" * 20,
            "k" * 512,
            string.ascii_letters + string.digits + "._~+/=-",
            (string.ascii_letters + string.digits)[:48],
        ],
    )
    @pytest.mark.parametrize(("mode", "stream"), CHAT_PATHS)
    def test_on_every_chat_path(self, client, _configure, key, mode, stream):
        _configure(key, mode=mode)
        if mode == "inject":
            fake = _FakeAsyncClient(
                post_json=_ok_chat_response("ok"), stream_lines=STREAM_LINES
            )
            patched = _patch_async_client(fake)
        elif stream:
            fake = _SequencedStreamClient([_sse_content_lines(["Hi"])])
            patched = _patch_async_client(fake)
        else:
            fake = _SequencedClient([_tools_mode_response_text("Just text.")])
            patched = _patch_tool_loop_client(fake)
        with patched as ctor:
            r = client.post("/v1/chat/completions", json=_body(UNROUTED, stream))
        assert r.status_code == 200, r.text
        assert ctor.call_args.kwargs.get("headers") == {
            "Authorization": f"Bearer {key}"
        }

    def test_an_empty_shared_key_sends_no_header(self, client, _configure):
        """S4: an unlocked environment keeps working."""
        _configure("")
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(UNROUTED, False))
        assert r.status_code == 200, r.text
        assert ctor.call_args.kwargs.get("headers") == {}


class TestTheHeaderBuilder:
    """S5 / S6: the embed and summariser keys are the same Vault value."""

    @pytest.mark.parametrize("kind", sorted(MALFORMED))
    def test_no_header_and_no_value_in_the_log(self, caplog, kind):
        from pydantic import SecretStr

        from audittrace.routes._llama_client import llama_auth_headers

        with caplog.at_level(logging.DEBUG):
            assert llama_auth_headers(MALFORMED[kind]) == {}
            assert llama_auth_headers(SecretStr(MALFORMED[kind])) == {}
        assert "malformed" in caplog.text
        assert "MARK" not in caplog.text

    def test_a_good_key_and_no_key_log_nothing(self, caplog):
        from audittrace.routes._llama_client import llama_auth_headers

        with caplog.at_level(logging.DEBUG):
            assert llama_auth_headers(GOOD) == {"Authorization": f"Bearer {GOOD}"}
            assert llama_auth_headers("") == {}
        assert "malformed" not in caplog.text

    @pytest.mark.parametrize("kind", ["newline", "non-ascii"])
    async def test_the_embedder_sends_no_header_and_names_no_key(self, caplog, kind):
        from audittrace.services.embedder import EmbeddingServerError, embed_via_nomic

        seen: list[httpx.Request] = []

        def refuse(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(401)

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as cl:
            with (
                caplog.at_level(logging.DEBUG),
                pytest.raises(EmbeddingServerError) as caught,
            ):
                await embed_via_nomic(
                    ["x"],
                    embed_url=DEFAULT_URL,
                    model="m",
                    api_key=MALFORMED[kind],
                    client=cl,
                    max_attempts=1,
                )
        assert [r.headers.get("authorization") for r in seen] == [None]
        assert "MARK" not in str(caught.value) and "MARK" not in caplog.text
