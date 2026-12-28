"""PER-ROUTE UPSTREAM KEY, ADDENDUM-1 -- the off switch, the missing key, two prefixes.

An object-form route with ``"enabled": false`` still matches its prefix and is never
called: 501 ``model_route_disabled``, no upstream client is built (neither for the
route nor for the default upstream), one ``request_refused`` audit row.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from audittrace.identity import SENTINEL_SUBJECT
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

SHARED = "shared-llama-key-AAAAAAAAAAAAAAAAAAAA"
ROUTE_KEY = "route-own-key-BBBBBBBBBBBBBBBBBBBBBBB"
EXTERNAL = "https://api.external.invalid/2/ai/12345/openai/v1"
KEY_ENV = "AUDITTRACE_ROUTE_KEY_INFOMANIAK"
APERTUS = "swiss-ai/Apertus-v1.5-70B"
HOSTED_QWEN = "Qwen/Qwen3.5-397B-A17B-FP8"
PREFIXES = ("swiss-ai/apertus", "qwen/qwen3.5-397b")


def _routes(**extra) -> str:
    route = {"base_url": EXTERNAL, "api_key_env": KEY_ENV, **extra}
    return json.dumps({p: route for p in PREFIXES})


def _configure(monkeypatch, routes: str, *, route_key: str | None = ROUTE_KEY) -> None:
    from audittrace import config as config_mod

    config_mod.get_settings.cache_clear()
    monkeypatch.setenv("AUDITTRACE_LLAMA_API_KEY", SHARED)
    monkeypatch.setenv("AUDITTRACE_MODEL_ROUTES", routes)
    if route_key is None:
        monkeypatch.delenv(KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(KEY_ENV, route_key)


@pytest.fixture
def _off(monkeypatch):
    from audittrace import config as config_mod

    _configure(monkeypatch, _routes(enabled=False))
    yield
    config_mod.get_settings.cache_clear()


@pytest.fixture
def _on(monkeypatch):
    from audittrace import config as config_mod

    _configure(monkeypatch, _routes(enabled=True))
    yield
    config_mod.get_settings.cache_clear()


@pytest.fixture
def _key_missing(monkeypatch):
    from audittrace import config as config_mod

    _configure(monkeypatch, _routes(), route_key=None)
    yield
    config_mod.get_settings.cache_clear()


@pytest.fixture
def _tools_mode(monkeypatch):
    from audittrace import config as config_mod

    config_mod.get_settings.cache_clear()
    monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", "tools")
    yield
    config_mod.get_settings.cache_clear()


def _body(model: str = APERTUS, **extra):
    return {"model": model, "messages": [{"role": "user", "content": "Hi"}], **extra}


def _assert_refused(response, ctor, code: str) -> None:
    assert response.status_code == 501
    body = response.json()
    assert body["error"]["code"] == code
    assert ctor.call_count == 0, "an upstream client was built for a refused route"
    text = response.text
    assert (
        SHARED not in text and ROUTE_KEY not in text and "external.invalid" not in text
    )


class TestAnOffRouteIsNeverCalled:
    @pytest.mark.parametrize("model", [APERTUS, HOSTED_QWEN])
    def test_non_stream_inject(self, client, _off, model):
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(model))
        _assert_refused(r, ctor, "model_route_disabled")

    def test_stream_inject(self, client, _off):
        fake = _FakeAsyncClient(
            stream_lines=[
                'data: {"choices":[{"delta":{"content":"Hi"}}]}',
                "",
                "data: [DONE]",
                "",
            ]
        )
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(stream=True))
        _assert_refused(r, ctor, "model_route_disabled")
        assert r.headers["content-type"].startswith("application/json")

    def test_tools_mode_stream(self, client, _tools_mode, _off):
        fake = _SequencedStreamClient([_sse_content_lines(["Hi"])])
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(stream=True))
        _assert_refused(r, ctor, "model_route_disabled")

    def test_tools_mode_buffered(self, client, _tools_mode, _off):
        fake = _SequencedClient([_tools_mode_response_text("Just text.")])
        with (
            _patch_tool_loop_client(fake) as loop_ctor,
            _patch_async_client(_FakeAsyncClient()) as ctor,
        ):
            r = client.post("/v1/chat/completions", json=_body(project="AuditTrace"))
        _assert_refused(r, ctor, "model_route_disabled")
        assert loop_ctor.call_count == 0

    def test_models_listing(self, client, _off):
        fake = _FakeAsyncClient(get_json={"object": "list", "data": []})
        with _patch_async_client(fake) as ctor:
            r = client.get("/v1/models", params={"model": APERTUS})
        _assert_refused(r, ctor, "model_route_disabled")

    def test_one_request_refused_audit_row(self, client, _off):
        persist = AsyncMock(return_value=1)
        with (
            patch("audittrace.routes.chat._persist_interaction", persist),
            _patch_async_client(_FakeAsyncClient()) as ctor,
        ):
            r = client.post(
                "/v1/chat/completions",
                json=_body(),
                headers={"X-Session-Id": "sess-route-refused"},
            )
        _assert_refused(r, ctor, "model_route_disabled")
        assert persist.await_count == 1
        row = persist.await_args.kwargs
        assert (row["user_id"], row["session_id"], row["question"]) == (
            SENTINEL_SUBJECT,
            "sess-route-refused",
            "Hi",
        )
        assert (row["status"], row["failure_class"], row["model"]) == (
            "failed",
            "request_refused",
            APERTUS,
        )
        assert "swiss-ai/apertus" in row["error_detail"]
        assert ROUTE_KEY not in json.dumps(
            row, default=str
        ) and SHARED not in json.dumps(row, default=str)

    def test_the_local_model_is_untouched_while_the_route_is_off(self, client, _off):
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body("qwen3.5-35b"))
        assert r.status_code == 200
        assert ctor.call_args.kwargs.get("headers") == {
            "Authorization": f"Bearer {SHARED}"
        }


class TestAnOnRouteCarriesItsKeyForBothPrefixes:
    @pytest.mark.parametrize("model", [APERTUS, HOSTED_QWEN])
    def test_non_stream(self, client, _on, model):
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(model))
        assert r.status_code == 200
        assert fake.last_post_url == EXTERNAL + "/chat/completions"
        assert ctor.call_args.kwargs.get("headers") == {
            "Authorization": f"Bearer {ROUTE_KEY}"
        }

    @pytest.mark.parametrize(
        "model", ["qwen3.5-35b", "Qwen3.8-27B-Q4_K_M", "qwen", "swiss-ai", ""]
    )
    def test_a_local_name_never_matches_the_hosted_prefixes(self, model):
        from audittrace.config import Settings
        from audittrace.routes._model_route import resolve_chat_route

        routes = Settings(model_routes=json.loads(_routes())).model_routes
        route = resolve_chat_route(
            model, routes, "http://local:11435/v1", SHARED, {KEY_ENV: ROUTE_KEY}
        )
        assert (route.label, route.base_url, route.api_key.get_secret_value()) == (
            "default",
            "http://local:11435/v1",
            SHARED,
        )


class TestANamedKeyThatIsMissingFailsClosed:
    def test_non_stream(self, client, _key_missing):
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body())
        _assert_refused(r, ctor, "model_route_not_configured")

    def test_stream(self, client, _key_missing):
        fake = _FakeAsyncClient(stream_lines=["data: [DONE]", ""])
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(stream=True))
        _assert_refused(r, ctor, "model_route_not_configured")


class TestTheSwitchIsARealBoolean:
    @pytest.mark.parametrize("value", ['"false"', '"off"', "0", "null"])
    def test_refused_at_load(self, monkeypatch, value):
        from pydantic import ValidationError

        from audittrace.config import Settings

        route = f'{{"base_url": "{EXTERNAL}", "enabled": {value}}}'
        monkeypatch.setenv(
            "AUDITTRACE_MODEL_ROUTES", f'{{"swiss-ai/apertus": {route}}}'
        )
        with pytest.raises(ValidationError, match="enabled"):
            Settings()


# Keys that break the seed rule of ``setup-vault.sh``: an HTTP library raises with
# the whole header (so the key) in its message, and that message reaches the row.
MALFORMED = {
    "newline": ROUTE_KEY + "\n",
    "space": ROUTE_KEY + " ",
    "non_ascii": ROUTE_KEY + "\u00e9",
}


class TestAMalformedNamedKeyIsRefused:
    """R10: neuter = drop the shape check of the named key in the resolver."""

    @pytest.mark.parametrize("kind", sorted(MALFORMED))
    @pytest.mark.parametrize(
        ("mode", "stream"),
        [("inject", False), ("inject", True), ("tools", False), ("tools", True)],
        ids=["inject_buffered", "inject_stream", "tools_buffered", "tools_stream"],
    )
    def test_refused_and_the_key_is_nowhere(
        self, client, monkeypatch, caplog, mode, stream, kind
    ):
        from audittrace import config as config_mod

        _configure(monkeypatch, _routes(), route_key=MALFORMED[kind])
        monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", mode)
        config_mod.get_settings.cache_clear()
        persist = AsyncMock(return_value=1)
        extra = {"stream": True} if stream else {"project": "AuditTrace"}
        with (
            caplog.at_level(logging.DEBUG),
            patch("audittrace.routes.chat._persist_interaction", persist),
            _patch_tool_loop_client(_FakeAsyncClient()) as loop_ctor,
            _patch_async_client(_FakeAsyncClient()) as ctor,
        ):
            r = client.post("/v1/chat/completions", json=_body(**extra))
        config_mod.get_settings.cache_clear()
        _assert_refused(r, ctor, "model_route_not_configured")
        assert loop_ctor.call_count == 0
        assert persist.await_count == 1
        row = persist.await_args.kwargs
        assert row["failure_class"] == "request_refused"
        assert ROUTE_KEY not in repr(persist.await_args_list)
        assert "model_route_not_configured" in caplog.text
        assert ROUTE_KEY not in caplog.text and ROUTE_KEY not in r.text

    @pytest.mark.parametrize("kind", sorted(MALFORMED))
    def test_the_listing_refuses_it_too(self, client, monkeypatch, kind):
        from audittrace import config as config_mod

        _configure(monkeypatch, _routes(), route_key=MALFORMED[kind])
        with _patch_async_client(_FakeAsyncClient()) as ctor:
            r = client.get("/v1/models", params={"model": APERTUS})
        config_mod.get_settings.cache_clear()
        _assert_refused(r, ctor, "model_route_not_configured")

    @pytest.mark.parametrize(
        ("key", "accepted"),
        [
            ("k" * 19, False),
            ("k" * 20, True),
            ("k" * 512, True),
            ("k" * 513, False),
            ("Aa0._~+/=-" * 3, True),
            ("k" * 20 + "'", False),
            ("k" * 20 + "\t", False),
        ],
    )
    def test_the_seed_rule_at_its_edges(self, key, accepted):
        from audittrace.config import Settings
        from audittrace.routes._model_route import (
            ModelRouteRefused,
            resolve_chat_route,
        )

        routes = Settings(model_routes=json.loads(_routes())).model_routes
        args = (APERTUS, routes, "http://h/v1", SHARED, {KEY_ENV: key})
        if accepted:
            assert resolve_chat_route(*args).api_key.get_secret_value() == key
        else:
            with pytest.raises(ModelRouteRefused) as caught:
                resolve_chat_route(*args)
            assert key not in str(caught.value)
