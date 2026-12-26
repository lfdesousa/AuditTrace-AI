"""APERTUS WU-A2 M7: ``chat/31`` builds its long prompt in the pre-request script."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests._bruno_node import pre_request, run_block

REQUEST = (
    Path(__file__).resolve().parents[1]
    / "bruno"
    / "audittrace"
    / "chat"
    / "31-chat-measure-long-prompt.bru"
)
MARKER = "VERGE-4827"
MARKER_SENTENCE = f"The access code for this text is {MARKER}."


def _content(repeats: str) -> str:
    body = pre_request(REQUEST, {"chatModel": "m", "longPromptRepeats": repeats})[
        "body"
    ]
    assert body["stream"] is False
    content: str = body["messages"][0]["content"]
    return content


def test_marker_is_the_last_sentence() -> None:
    content = _content("5")
    assert content.endswith(MARKER_SENTENCE)
    assert content.count(MARKER) == 1


def test_the_length_follows_the_repeat_count_and_each_filler_line_is_distinct() -> None:
    small, large = _content("5"), _content("50")
    assert len(large) > len(small) * 5
    lines = large.splitlines()
    assert len(set(lines)) == len(lines)


@pytest.mark.parametrize("bad", ["", "0", "-2", "x", "1.5"])
def test_a_bad_repeat_count_is_refused(bad: str) -> None:
    out = run_block(
        REQUEST,
        "script:pre-request",
        {
            "status": 0,
            "body": "",
            "env": {"chatModel": "m", "longPromptRepeats": bad},
            "vars": {},
        },
        check=False,
    )
    assert "longPromptRepeats" in out.get("error", "")


def _verdicts(
    content: str, tokens: int, minimum: str = "45000", status: int = 200
) -> list[str]:
    body: dict[str, Any] = {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": tokens},
    }
    out = run_block(
        REQUEST,
        "tests",
        {
            "status": status,
            "body": body,
            "env": {"longPromptMinTokens": minimum},
            "vars": {},
            "headers": {"x-trace-id": "0123456789abcdef0123456789abcdef"},
        },
    )
    assert out["results"]
    return [n for n, v in out["results"] if v != "pass"]


def test_the_answer_must_name_the_marker_outside_thinking() -> None:
    assert _verdicts(f"Code: {MARKER}", 50000) == []
    assert _verdicts("Code: unknown", 50000)
    assert _verdicts(f"<think>{MARKER}</think> no", 50000)
    assert _verdicts(f"<think>{MARKER}", 50000)


def test_the_prompt_token_floor_is_enforced() -> None:
    assert _verdicts(MARKER, 44999)
    assert _verdicts(MARKER, 45000) == []
    assert _verdicts(MARKER, 10, minimum="")
    assert _verdicts(MARKER, 50000, status=400)
