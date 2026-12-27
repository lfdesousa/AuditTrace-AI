"""APERTUS WU-A2 M6: ``chat/28`` is green only on a 4xx that names a limit of its own."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._bruno_node import run_block

REQUEST = (
    Path(__file__).resolve().parents[1]
    / "bruno"
    / "audittrace"
    / "chat"
    / "28-chat-measure-oversized-max-tokens.bru"
)


def _failed(message: str, status: int = 400) -> list[str]:
    out = run_block(
        REQUEST,
        "tests",
        {
            "status": status,
            "body": {"error": {"message": message}},
            "env": {"oversizedMaxTokens": "10000000"},
            "vars": {},
            "headers": {"x-trace-id": "0123456789abcdef0123456789abcdef"},
        },
    )
    assert out["results"]
    return [n for n, v in out["results"] if v != "pass"]


@pytest.mark.parametrize(
    "message",
    [
        "This model's maximum context length is 65536 tokens, you asked for 10000000.",
        "maximum context length is 131,072 tokens",
    ],
)
def test_a_stated_limit_is_green(message: str) -> None:
    assert _failed(message) == []


@pytest.mark.parametrize(
    "message",
    [
        "max_tokens=10000000 is too large",
        "max_tokens 10,000,000 is too large",
        "max_tokens 10'000'000 is too large",
        "max_tokens is too large",
    ],
)
def test_an_echo_of_the_requested_value_is_red(message: str) -> None:
    assert _failed(message) == ["the upstream message states the limit"]


def test_a_completion_is_red() -> None:
    assert _failed("limit 65536", status=200)
