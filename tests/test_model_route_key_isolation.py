"""PER-ROUTE UPSTREAM KEY -- which key each chat upstream gets (ADR-024 untouched).

The shared llama key (``AUDITTRACE_LLAMA_API_KEY``) goes to the default upstream, and
to a string-form route only when that route has the default upstream's origin. Every
other route gets its own key (``api_key_env``) or no ``Authorization`` header.

Each test names the neuter that reddens it in its docstring or class docstring:

* G1: a string route keeps the shared key -> the five path tests.
* G2 / G3: the object route gets the shared key, or one site is reverted to
  ``settings.llama_api_key`` -> the object-route test of that path.
* G4: drop the origin equality -> ``test_same_origin_string_route_keeps_the_key``.
* G5: compare ``netloc`` strings -> ``TestOriginEquality``.
* G7 / GB3: drop a validator -> ``TestConfigRefusals``.
* G8: declare ``api_key: str`` -> ``TestNoKeyInReprLogsOrTraces``.
* GB1: pass the route to a traced function -> ``TestStructuralPins``.
* GA6: add a second resolution in a mode path -> ``TestStructuralPins``.
* GB2: remove 401 from ``_HOP_CREDENTIAL_STATUSES`` -> the non-stream 401 test.
"""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from langfuse._utils.serializer import EventSerializer
from pydantic import SecretStr, ValidationError

from tests.test_chat_nonstream_upstream_status import _Upstream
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
EXTERNAL = "https://api.external.invalid/v1"
MODEL = "swiss-ai/Apertus-v1.5-70B"
KEY_ENV = "AUDITTRACE_ROUTE_KEY_INFOMANIAK"
SHARED_HEADERS = {"Authorization": f"Bearer {SHARED}"}
ROUTE_HEADERS = {"Authorization": f"Bearer {ROUTE_KEY}"}
ROUTES_SRC = Path(__file__).resolve().parents[1] / "src" / "audittrace" / "routes"
STREAM_LINES = [
    'data: {"choices":[{"delta":{"content":"Hi"}}]}',
    "",
    "data: [DONE]",
    "",
]


def _object_routes(**extra: object) -> str:
    route = {"base_url": EXTERNAL, "api_key_env": KEY_ENV, **extra}
    return json.dumps({"swiss-ai/apertus": route})


@pytest.fixture
def _env(monkeypatch):
    """Configure ``AUDITTRACE_MODEL_ROUTES`` (and keys); settings cache cleared."""
    from audittrace import config as config_mod

    def configure(routes: str) -> None:
        config_mod.get_settings.cache_clear()
        monkeypatch.setenv("AUDITTRACE_LLAMA_API_KEY", SHARED)
        monkeypatch.setenv(KEY_ENV, ROUTE_KEY)
        monkeypatch.setenv("AUDITTRACE_MODEL_ROUTES", routes)

    yield configure
    config_mod.get_settings.cache_clear()


@pytest.fixture
def _string_route(_env):
    _env(json.dumps({"swiss-ai/apertus": EXTERNAL}))


@pytest.fixture
def _object_route(_env):
    _env(_object_routes())


@pytest.fixture
def _tools_mode(monkeypatch):
    from audittrace import config as config_mod

    config_mod.get_settings.cache_clear()
    monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", "tools")
    yield
    config_mod.get_settings.cache_clear()


def _body(**extra):
    return {"model": MODEL, "messages": [{"role": "user", "content": "Hi"}], **extra}


def _headers_of_each_path(client, path: str) -> tuple[dict, str | None]:
    """Drive one of the five client construction sites; return (headers, url)."""
    if path == "non_stream_inject":
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body())
        url = fake.last_post_url
    elif path == "stream_inject":
        fake = _FakeAsyncClient(stream_lines=STREAM_LINES)
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(stream=True))
        url = None
    elif path == "tools_stream":
        fake = _SequencedStreamClient([_sse_content_lines(["Hi"])])
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(stream=True))
        url = None
    elif path == "tools_buffered":
        fake = _SequencedClient([_tools_mode_response_text("Just text.")])
        with _patch_tool_loop_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body(project="AuditTrace"))
        url = None
    else:
        fake = _FakeAsyncClient(get_json={"object": "list", "data": []})
        with _patch_async_client(fake) as ctor:
            r = client.get("/v1/models", params={"model": MODEL})
        url = fake.last_get_url
    assert r.status_code == 200, r.text
    assert ctor.call_count >= 1
    return ctor.call_args.kwargs.get("headers"), url


INJECT_PATHS = ["non_stream_inject", "stream_inject", "models"]
TOOLS_PATHS = ["tools_stream", "tools_buffered"]


class TestSharedKeyNeverReachesAnExternalStringRoute:
    """G1: neuter = the string route keeps the shared key."""

    @pytest.mark.parametrize("path", INJECT_PATHS)
    def test_inject_and_listing(self, client, _string_route, path):
        headers, url = _headers_of_each_path(client, path)
        assert headers == {}, "shared key sent to the routed host"
        assert url in (None, EXTERNAL + "/chat/completions", EXTERNAL + "/models")

    @pytest.mark.parametrize("path", TOOLS_PATHS)
    def test_tools_mode(self, client, _tools_mode, _string_route, path):
        headers, _ = _headers_of_each_path(client, path)
        assert headers == {}, "shared key sent to the routed host"


class TestTheObjectRouteCarriesItsOwnKeyOnEverySite:
    """G2/G3: neuter = the object route gets the shared key / a site is reverted."""

    @pytest.mark.parametrize("path", INJECT_PATHS)
    def test_inject_and_listing(self, client, _object_route, path):
        headers, _ = _headers_of_each_path(client, path)
        assert headers == ROUTE_HEADERS

    @pytest.mark.parametrize("path", TOOLS_PATHS)
    def test_tools_mode(self, client, _tools_mode, _object_route, path):
        headers, _ = _headers_of_each_path(client, path)
        assert headers == ROUTE_HEADERS

    def test_object_route_without_key_name_sends_no_header(self, client, _env):
        _env(json.dumps({"swiss-ai/apertus": {"base_url": EXTERNAL}}))
        headers, _ = _headers_of_each_path(client, "non_stream_inject")
        assert headers == {}


class TestDefaultUpstreamKeepsTheSharedKey:
    def test_unrouted_model_non_stream(self, client, _string_route):
        fake = _FakeAsyncClient(post_json=_ok_chat_response("ok"))
        with _patch_async_client(fake) as ctor:
            r = client.post(
                "/v1/chat/completions",
                json={
                    "model": "qwen3.5-35b",
                    "messages": [{"role": "user", "content": "Hi"}],
                },
            )
        assert r.status_code == 200
        assert ctor.call_args.kwargs.get("headers") == SHARED_HEADERS

    def test_same_origin_string_route_keeps_the_key(self, client, _env):
        """G4: neuter = a string route never gets the shared key."""
        from audittrace.config import get_settings

        _env("{}")
        default = get_settings().llama_url
        _env(json.dumps({"swiss-ai/apertus": default}))
        headers, _ = _headers_of_each_path(client, "non_stream_inject")
        assert headers == SHARED_HEADERS


def _resolve(routes: dict, model: str, default: str, environ: dict | None = None):
    from audittrace.config import Settings
    from audittrace.routes._model_route import resolve_chat_route

    parsed = Settings(model_routes=routes).model_routes
    return resolve_chat_route(model, parsed, default, SHARED, environ or {})


class TestOriginEquality:
    """G5: neuter = compare ``netloc`` strings."""

    @pytest.mark.parametrize(
        ("route", "default"),
        [
            ("HTTP://Host:80/v1", "http://host/v1"),
            ("https://host/v1", "https://HOST:443/other"),
            ("http://host:11435/v1", "http://host:11435/v1"),
        ],
    )
    def test_same_origin_gets_the_key(self, route, default):
        got = _resolve({"m": route}, "m-1", default)
        assert got.api_key.get_secret_value() == SHARED

    @pytest.mark.parametrize(
        ("route", "default"),
        [
            ("http://host:8080/v1", "http://host/v1"),
            ("https://host/v1", "http://host/v1"),
            ("http://other/v1", "http://host/v1"),
            # the SAME explicit port: only the scheme differs
            ("https://host:8443/v1", "http://host:8443/v1"),
            ("http://host:8443/v1", "https://host:8443/v1"),
        ],
    )
    def test_other_port_scheme_or_host_gets_nothing(self, route, default):
        got = _resolve({"m": route}, "m-1", default)
        assert got.api_key.get_secret_value() == ""
        assert got.label == "m" and got.base_url == route

    def test_the_default_match_and_the_host_field(self):
        got = _resolve({}, "anything", "http://host:11435/v1")
        assert (got.label, got.host) == ("default", "host:11435")
        assert got.api_key.get_secret_value() == SHARED

    def test_the_named_key_is_read_from_the_process_environment(self, monkeypatch):
        from audittrace.config import Settings
        from audittrace.routes._model_route import resolve_chat_route

        monkeypatch.setenv(KEY_ENV, ROUTE_KEY)
        routes = Settings(model_routes=json.loads(_object_routes())).model_routes
        got = resolve_chat_route("swiss-ai/apertus", routes, "http://h/v1", SHARED)
        assert got.api_key.get_secret_value() == ROUTE_KEY

    @pytest.mark.parametrize("environ", [{}, {KEY_ENV: ""}])
    def test_unset_or_empty_named_key_is_refused(self, environ):
        """G6: neuter = fall back to the shared key or to no header."""
        from audittrace.routes._model_route import ModelRouteRefused

        with pytest.raises(ModelRouteRefused) as caught:
            _resolve(json.loads(_object_routes()), MODEL, "http://h/v1", environ)
        assert caught.value.code == "model_route_not_configured"
        assert caught.value.label == "swiss-ai/apertus"
        assert "external.invalid" not in str(caught.value)


class TestConfigRefusals:
    """G7 (object form) and GB3 (string form): neuter = drop the validator."""

    @pytest.mark.parametrize(
        "route",
        [
            {"base_url": EXTERNAL, "api_key_env": "AUDITTRACE_POSTGRES_URL"},
            {"base_url": EXTERNAL, "api_key_env": "AUDITTRACE_ROUTE_KEY_lower"},
            {"base_url": EXTERNAL, "api_key_env": "AUDITTRACE_ROUTE_KEY_" + "A" * 49},
            {"base_url": "ftp://host/v1"},
            {"base_url": "https:///v1"},
            {"base_url": "https://user:pw@host/v1"},
            {"base_url": "https://host/v1?x=1"},
            {"base_url": "https://host/v1#frag"},
            {"base_url": "https://host:99999/v1"},
            {"base_url": EXTERNAL, "api_key": "inline-value"},
            {"api_key_env": KEY_ENV},
            "ftp://host/v1",
            "host:11435/v1",
            "https://user:pw@host/v1",
            "https://host/v1?x=1",
        ],
    )
    def test_refused_at_load(self, route):
        from audittrace.config import Settings

        with pytest.raises(ValidationError):
            Settings(model_routes={"m": route})

    @pytest.mark.parametrize(
        "route",
        ["ftp://host/v1", "http://host:0/v1", "https://user:s3cretpassword@host/v1"],
    )
    def test_a_refused_string_route_names_its_prefix(self, route):
        from audittrace.config import Settings

        with pytest.raises(ValidationError) as caught:
            Settings(model_routes={"good": EXTERNAL, "bad-one": route})
        text = str(caught.value)
        assert "route 'bad-one'" in text and "good" not in text
        assert "s3cretpassword" not in text

    def test_a_port_that_is_not_a_number_is_not_quoted(self):
        from audittrace.config import Settings

        with pytest.raises(ValidationError) as caught:
            Settings(model_routes={"m": "http://host:s3cretpassword/v1"})
        assert "port must be a number" in str(caught.value)
        assert "s3cretpassword" not in str(caught.value)

    def test_a_trailing_newline_in_the_key_name_is_refused(self):
        from audittrace.config import Settings

        with pytest.raises(ValidationError):
            Settings(
                model_routes={
                    "m": {"base_url": EXTERNAL, "api_key_env": KEY_ENV + "\n"}
                }
            )

    @pytest.mark.parametrize(
        "route", [EXTERNAL, {"base_url": EXTERNAL}], ids=["string", "object"]
    )
    def test_an_empty_prefix_is_refused(self, route):
        from audittrace.config import Settings

        with pytest.raises(ValidationError, match="empty route prefix"):
            Settings(model_routes={"": route})

    @pytest.mark.parametrize("form", ["string", "object"])
    def test_a_refused_url_with_credentials_is_never_printed(self, form):
        """Neuter: drop ``hide_input_in_errors``."""
        from audittrace.config import ModelRoute, Settings

        url = "https://user:s3cretpassword@host/v1"
        route = url if form == "string" else {"base_url": url}
        with pytest.raises(ValidationError) as caught:
            Settings(model_routes={"m": route})
        text = str(caught.value) + repr(caught.value)
        assert "credentials" in text and "s3cretpassword" not in text
        if form == "object":
            with pytest.raises(ValidationError) as direct:
                ModelRoute(base_url=url)
            assert "s3cretpassword" not in str(direct.value)

    def test_both_valid_forms_load(self):
        from audittrace.config import ModelRoute, Settings

        routes = Settings(
            model_routes={"a": EXTERNAL, "b": {"base_url": EXTERNAL}}
        ).model_routes
        assert routes["a"] == EXTERNAL
        assert isinstance(routes["b"], ModelRoute) and routes["b"].enabled is True


class TestNoKeyInReprLogsOrTraces:
    """G8: neuter = declare ``api_key: str`` on ``ResolvedChatRoute``."""

    def test_repr_and_langfuse_serializer(self):
        got = _resolve(
            json.loads(_object_routes()), MODEL, "http://h/v1", {KEY_ENV: ROUTE_KEY}
        )
        assert isinstance(got.api_key, SecretStr)
        for text in (
            repr(got),
            str(got),
            json.dumps({"a": [got]}, cls=EventSerializer),
        ):
            assert ROUTE_KEY not in text and SHARED not in text
        assert "swiss-ai/apertus" in json.dumps(got, cls=EventSerializer)

    def test_a_routed_turn_and_a_refused_turn_log_no_key(
        self, client, _object_route, monkeypatch, caplog
    ):
        with caplog.at_level(logging.DEBUG):
            _headers_of_each_path(client, "non_stream_inject")
            monkeypatch.delenv(KEY_ENV)
            with _patch_async_client(_FakeAsyncClient()):
                refused = client.post("/v1/chat/completions", json=_body())
        assert refused.status_code == 501
        assert "model_route_not_configured" in caplog.text
        assert ROUTE_KEY not in caplog.text and SHARED not in caplog.text

    def test_the_header_builder_unwraps_a_secret(self):
        from audittrace.routes._llama_client import llama_auth_headers

        assert llama_auth_headers(SecretStr(ROUTE_KEY)) == ROUTE_HEADERS
        assert llama_auth_headers(SecretStr("")) == {}


class TestTheListingRefusalWritesNoAuditRow:
    def test_listing_of_an_unconfigured_route(self, client, _object_route, monkeypatch):
        monkeypatch.delenv(KEY_ENV)
        persist = AsyncMock(return_value=1)
        with (
            patch("audittrace.routes.chat._persist_interaction", persist),
            _patch_async_client(_FakeAsyncClient()) as ctor,
        ):
            r = client.get("/v1/models", params={"model": MODEL})
        assert r.status_code == 501
        assert r.json()["error"]["code"] == "model_route_not_configured"
        assert ctor.call_count == 0 and persist.await_count == 0


def _refusal_upstream(status: int) -> _Upstream:
    raw = json.dumps(
        {"error": {"message": "Invalid API Key", "type": "auth_error", "code": status}}
    ).encode()
    return _Upstream(status, raw)


class TestAProviderRefusalOfAKeylessRouteIsA502:
    """GB2: neuter = remove 401 from ``_HOP_CREDENTIAL_STATUSES``."""

    @pytest.mark.parametrize("status", [401, 403])
    def test_non_stream(self, client, _string_route, status):
        fake = _refusal_upstream(status)
        with _patch_async_client(fake) as ctor:
            r = client.post("/v1/chat/completions", json=_body())
        assert ctor.call_args.kwargs.get("headers") == {}
        assert fake.post_calls[0]["url"] == EXTERNAL + "/chat/completions"
        assert r.status_code == 502
        assert r.json()["detail"] == f"llama-server returned {status}"
        assert SHARED not in r.text and "Invalid API Key" not in r.text

    @pytest.mark.parametrize("status", [401, 403])
    def test_stream_inject(self, client, _string_route, status):
        self._assert_stream_is_a_generic_502(client, status)

    @pytest.mark.parametrize("status", [401, 403])
    def test_stream_tools(self, client, _tools_mode, _string_route, status):
        self._assert_stream_is_a_generic_502(client, status)

    @staticmethod
    def _assert_stream_is_a_generic_502(client, status):
        with _patch_async_client(_refusal_upstream(status)) as ctor:
            r = client.post("/v1/chat/completions", json=_body(stream=True))
        assert ctor.call_args.kwargs.get("headers") == {}
        frames = [
            json.loads(line.removeprefix("data: "))
            for line in r.text.splitlines()
            if line.startswith("data: {") and '"error"' in line
        ]
        assert [f["error"]["message"] for f in frames] == [
            f"llama-server returned status {status}"
        ]
        assert frames[0]["error"]["status"] == 502
        assert "Invalid API Key" not in r.text and SHARED not in r.text


def _functions(path: Path):
    tree = ast.parse(path.read_text())
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    ]


def _calls_named(path: Path, name: str) -> list[str]:
    """``<enclosing top function>`` of every call of *name* in *path*."""
    tree = ast.parse(path.read_text())
    found: list[str] = []
    for top in tree.body:
        for node in ast.walk(top):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = (
                func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            )
            if called == name:
                found.append(getattr(top, "name", "<module>"))
    return found


class TestStructuralPins:
    def test_one_resolution_per_entry_point(self):
        """GA6 (A2-R15): neuter = a second resolution in a mode path."""
        chat = ROUTES_SRC / "chat.py"
        assert sorted(_calls_named(chat, "resolve_chat_route")) == [
            "_chat_completions_impl",
            "list_models",
        ]
        assert _calls_named(chat, "resolve_chat_upstream") == []

    def test_no_traced_function_takes_a_route_or_a_key(self):
        """GB1: neuter = add the route parameter to ``_prepare_tools_mode_trace``."""
        traced = []
        for path in sorted(ROUTES_SRC.glob("*.py")):
            for fn in _functions(path):
                decorators = [ast.unparse(d) for d in fn.decorator_list]
                if not any(d.startswith("_lf_observe") for d in decorators):
                    continue
                traced.append(fn.name)
                args = fn.args
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                    described = f"{arg.arg}: {ast.unparse(arg.annotation) if arg.annotation else ''}"
                    assert "ResolvedChatRoute" not in described, (fn.name, described)
                    assert "key" not in arg.arg.lower(), (fn.name, described)
                    assert arg.arg != "chat_route", (fn.name, described)
        assert sorted(traced) == [
            "_build_memory_context_with_trace",
            "_prepare_tools_mode_trace",
        ]
