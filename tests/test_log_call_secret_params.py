"""@log_call never puts a secret argument into the DEBUG log or the span.

Two emissions carry a decorated function's inputs: the DEBUG ``INPUT`` record
(``call_args`` / ``call_kwargs``) and the span's ``input.value``. A parameter
with a secret-shaped name is replaced by a marker in both, whether the value
arrived positionally or by keyword (``[REDACTED:bearer]`` when it holds a secret
registered for the request, ``[REDACTED:secret-param]`` otherwise); a pydantic
secret is masked wherever it sits; ``require_user``'s ``token`` (the raw bearer)
is one of those names.

The secret values here are deliberately NOT token-shaped and never registered,
so the older value scrubber cannot remove them: only the rule under test can.

Falsifiability: each case goes red when its rule is removed (the value shows,
or the marker is missing).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, SecretBytes, SecretStr
from starlette.requests import Request

from audittrace import telemetry
from audittrace.auth import require_user
from audittrace.identity import register_request_secret
from audittrace.logging_config import log_call, render_payload

MARKER = "[REDACTED:secret-param]"
BEARER = "[REDACTED:bearer]"
LOGGER_NAME = "tests.log_call_secret_params"
log = logging.getLogger(LOGGER_NAME)


def value() -> str:
    return f"plainvalue{uuid.uuid4().hex}"


class Emitted:
    """Everything the two input emissions produced."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []
        self.span: list[dict[str, Any]] = []
        self.set_attributes: list[Any] = []

    def input_record(self) -> logging.LogRecord:
        hits = [r for r in self.records if r.getMessage().startswith("INPUT ")]
        assert len(hits) == 1, [r.getMessage() for r in self.records]
        return hits[0]

    def log_input(self) -> str:
        record = self.input_record()
        return f"{record.__dict__['call_args']} {record.__dict__['call_kwargs']}"

    def span_input(self) -> str:
        values = [a["input.value"] for a in self.span if "input.value" in a]
        assert len(values) == 1, self.span
        return str(values[0])

    def everything(self) -> str:
        return json.dumps(
            [
                [str(r.__dict__) for r in self.records],
                [str(a) for a in self.span],
                [str(a) for a in self.set_attributes],
            ]
        )


@contextmanager
def capture(logger_name: str = LOGGER_NAME) -> Iterator[Emitted]:
    emitted = Emitted()
    handler = logging.Handler(level=logging.DEBUG)
    handler.emit = emitted.records.append  # type: ignore[method-assign]
    logger = logging.getLogger(logger_name)
    span = MagicMock()
    span.set_attribute.side_effect = lambda *a: emitted.set_attributes.append(a)

    @contextmanager
    def start_span(*_args: Any, **_kwargs: Any) -> Iterator[Any]:
        yield span

    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(telemetry, "start_span", start_span)
            patched.setattr(
                telemetry, "set_current_span_attributes", emitted.span.append
            )
            yield emitted
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def decorated(name: str) -> Any:
    """A decorated function with the parameters ``(first, <name>)``."""
    namespace: dict[str, Any] = {}
    exec(f"def target(first, {name}=None):\n    return None\n", namespace)  # noqa: S102
    return log_call(logger=log)(namespace["target"])


SECRET_NAMES = [
    "token",
    "access_token",
    "subject_token",
    "access_tokens",
    "refresh_tokens",
    "password",
    "db_passwd",
    "pwd",
    "passphrase",
    "secret",
    "client_secret",
    "secret_key",
    "secrets",
    "api_key",
    "api_keys",
    "apikey",
    "private_key",
    "access_key",
    "authorization",
    "auth_header",
    "headers",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "jwt",
    "bearer",
    "presigned_url",
    "signed_url",
    # plurals, numbered names, further key names
    "passwords",
    "auth_tokens",
    "id_tokens",
    "password1",
    "token_2",
    "creds",
    "access_keys",
    "private_keys",
    "signing_key",
    "signing_keys",
    "encryption_key",
    "encryption_keys",
    "kms_key",
    "hmac_key",
    "dsn",
    "connection_string",
    "code_verifier",
    "client_assertion",
    # camelCase and acronym forms
    "accessToken",
    "clientSecret",
    "apiKey",
    "APIKey",
    "OIDCToken",  # only the acronym break splits this one
    "signingKey",
    "oauth2Token",
    # any letter case
    "PASSWORD",
    "Authorization",
    "API_KEY",
]

PLAIN_NAMES = [
    "key",
    "keys",
    "logical_key",
    "object_key",
    "filename",
    "url",
    "jwks_url",
    "tokens",
    "max_tokens",
    "token_count",
    "signature_status",
    "author",
    "session_id",
    "tokenCount",
    "password_count2",
    "maxTokens",
    "connection",
    "code",
    "client_id",
    "sha256",
]


@pytest.mark.parametrize("name", SECRET_NAMES)
@pytest.mark.parametrize("how", ["positional", "keyword"])
def test_a_secret_named_parameter_reaches_neither_emission(name: str, how: str) -> None:
    planted = value()
    target = decorated(name)
    with capture() as emitted:
        if how == "positional":
            target("visible-first", planted)
        else:
            target("visible-first", **{name: planted})

    assert planted not in emitted.everything()
    # no partial value either
    assert planted[:16] not in emitted.everything()
    assert MARKER in emitted.span_input()
    assert MARKER in emitted.log_input()
    assert "visible-first" in emitted.span_input()


@pytest.mark.parametrize("name", PLAIN_NAMES)
def test_an_ordinary_parameter_is_still_shown(name: str) -> None:
    shown = value()
    with capture() as emitted:
        decorated(name)("first", **{name: shown})

    assert shown in emitted.log_input()
    assert shown in emitted.span_input()


def test_a_method_masks_the_parameter_after_self() -> None:
    class Service:
        @log_call(logger=log)
        def connect(self, password: str) -> None:
            return None

    planted = value()
    with capture() as emitted:
        Service().connect(planted)

    assert planted not in emitted.everything()
    assert MARKER in emitted.span_input()
    assert MARKER in emitted.log_input()


def test_every_value_of_a_secret_var_positional_is_masked() -> None:
    @log_call(logger=log)
    def target(first: str, *secrets: str, label: str = "") -> None:
        return None

    one, two = value(), value()
    with capture() as emitted:
        target("first", one, two, label="shown-label")

    assert one not in emitted.everything()
    assert two not in emitted.everything()
    assert "shown-label" in emitted.span_input()


def test_a_secret_named_extra_keyword_is_masked() -> None:
    @log_call(logger=log)
    def target(**options: str) -> None:
        return None

    planted = value()
    with capture() as emitted:
        target(client_secret=planted, plain="shown")

    assert planted not in emitted.everything()
    assert "shown" in emitted.span_input()


def test_an_async_function_is_masked_too() -> None:
    @log_call(logger=log)
    async def target(token: str) -> None:
        return None

    planted = value()
    with capture() as emitted:
        asyncio.run(target(planted))

    assert planted not in emitted.everything()
    assert MARKER in emitted.span_input()


def test_no_value_stays_none() -> None:
    with capture() as emitted:
        decorated("password")("first", None)

    assert MARKER not in emitted.everything()


# ── a registered request secret keeps the by-value marker ────────────────────


@pytest.mark.parametrize("how", ["positional", "keyword"])
@pytest.mark.parametrize(
    "shape", ["{}", "Bearer {}"], ids=["the value itself", "inside a header value"]
)
def test_a_registered_value_is_marked_by_the_registry(shape: str, how: str) -> None:
    """``[REDACTED:bearer]`` says the by-value registry caught the value; the
    parameter marker would say the same thing with registration broken."""
    planted = value()

    def run() -> Emitted:
        register_request_secret(planted)
        with capture() as emitted:
            if how == "positional":
                decorated("authorization")("first", shape.format(planted))
            else:
                decorated("authorization")("first", authorization=shape.format(planted))
        return emitted

    emitted = contextvars.copy_context().run(run)

    assert planted not in emitted.everything()
    assert BEARER in emitted.span_input()
    assert BEARER in emitted.log_input()
    assert MARKER not in emitted.span_input()
    # the whole value is replaced, not only the registered part
    assert "Bearer " not in emitted.span_input()


def test_another_secret_named_value_keeps_the_parameter_marker() -> None:
    registered, planted = value(), value()

    def run() -> Emitted:
        register_request_secret(registered)
        with capture() as emitted:
            decorated("password")("first", planted)
        return emitted

    emitted = contextvars.copy_context().run(run)

    assert planted not in emitted.everything()
    assert MARKER in emitted.span_input()
    assert BEARER not in emitted.span_input()


# ── pydantic secrets, whatever the parameter is called ───────────────────────


class _Holder(BaseModel):
    credential_of_the_route: SecretStr


@pytest.mark.parametrize(
    "secret",
    [SecretStr("plainvalue-str-secret"), SecretBytes(b"plainvalue-bytes-secret")],
    ids=["SecretStr", "SecretBytes"],
)
def test_a_pydantic_secret_is_marked_wherever_it_sits(secret: Any) -> None:
    for shape in (secret, {"nested": [secret]}, (secret,)):
        rendered = render_payload(shape, limit=2000)
        assert MARKER in rendered
        assert "plainvalue" not in rendered


@pytest.mark.parametrize("how", ["positional", "keyword"])
def test_a_secret_str_argument_is_masked_in_both_emissions(how: str) -> None:
    @log_call(logger=log)
    def target(first: str, material: SecretStr) -> None:
        return None

    planted = SecretStr(value())
    with capture() as emitted:
        if how == "positional":
            target("first", planted)
        else:
            target("first", material=planted)

    assert planted.get_secret_value() not in emitted.everything()
    assert MARKER in emitted.span_input()
    assert MARKER in emitted.log_input()


# ── require_user: its ``token`` parameter is the raw bearer ──────────────────


@pytest.mark.parametrize("how", ["positional", "keyword"])
def test_require_user_shows_the_request_and_never_the_token(how: str) -> None:
    planted = value()
    request = Request(
        {"type": "http", "method": "GET", "path": "/whoami", "headers": []}
    )
    with capture("audittrace.auth") as emitted:
        if how == "positional":
            asyncio.run(require_user(request, planted))
        else:
            asyncio.run(require_user(request=request, token=planted))

    assert planted not in emitted.everything()
    assert MARKER in emitted.span_input()
    assert MARKER in emitted.log_input()
