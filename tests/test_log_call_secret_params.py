"""@log_call never puts a secret argument into the DEBUG log or the span.

Two emissions carry a decorated function's inputs: the DEBUG ``INPUT`` record
(``call_args`` / ``call_kwargs``) and the span's ``input.value``. A parameter
with a secret-shaped name is replaced by one marker in both, whether the value
arrived positionally or by keyword; a pydantic secret is masked wherever it
sits; ``require_user`` (its input is the bearer token) logs no input at all.

The secret values here are deliberately NOT token-shaped and never registered,
so the older value scrubber cannot remove them: only the rule under test can.

Falsifiability: each case goes red when its rule is removed (the value shows,
or the marker is missing).
"""

from __future__ import annotations

import asyncio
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
from audittrace.logging_config import log_call, render_payload

MARKER = "[REDACTED:secret-param]"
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
]


@pytest.mark.parametrize("name", SECRET_NAMES)
@pytest.mark.parametrize("how", ["positional", "keyword"])
def test_a_secret_named_parameter_reaches_neither_emission(name: str, how: str) -> None:
    secret = value()
    target = decorated(name)
    with capture() as emitted:
        if how == "positional":
            target("visible-first", secret)
        else:
            target("visible-first", **{name: secret})

    assert secret not in emitted.everything()
    # no partial value either
    assert secret[:16] not in emitted.everything()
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

    secret = value()
    with capture() as emitted:
        Service().connect(secret)

    assert secret not in emitted.everything()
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

    secret = value()
    with capture() as emitted:
        target(client_secret=secret, plain="shown")

    assert secret not in emitted.everything()
    assert "shown" in emitted.span_input()


def test_an_async_function_is_masked_too() -> None:
    @log_call(logger=log)
    async def target(token: str) -> None:
        return None

    secret = value()
    with capture() as emitted:
        asyncio.run(target(secret))

    assert secret not in emitted.everything()
    assert MARKER in emitted.span_input()


def test_no_value_stays_none() -> None:
    with capture() as emitted:
        decorated("password")("first", None)

    assert MARKER not in emitted.everything()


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

    secret = SecretStr(value())
    with capture() as emitted:
        if how == "positional":
            target("first", secret)
        else:
            target("first", material=secret)

    assert secret.get_secret_value() not in emitted.everything()
    assert MARKER in emitted.span_input()
    assert MARKER in emitted.log_input()


# ── require_user: its input is the bearer token ──────────────────────────────


@pytest.mark.parametrize("how", ["positional", "keyword"])
def test_require_user_logs_no_input_at_all(how: str) -> None:
    secret = value()
    request = Request(
        {"type": "http", "method": "GET", "path": "/whoami", "headers": []}
    )
    with capture("audittrace.auth") as emitted:
        if how == "positional":
            asyncio.run(require_user(request, secret))
        else:
            asyncio.run(require_user(request=request, token=secret))

    assert secret not in emitted.everything()
    assert not [r for r in emitted.records if r.getMessage().startswith("INPUT ")]
    assert not [a for a in emitted.span if "input.value" in a]
    # the decorated call itself was observed: its output is still recorded
    assert [a for a in emitted.span if "output.value" in a]
