"""A system message whose ``content`` is a list of parts (both memory modes).

The OpenAI schema allows ``content`` to be a string or a list of part objects. The
memory context used to be concatenated with that value, so a list raised
``TypeError`` before any upstream call. Each test names the change that turns it red.

No network: the upstream is ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from audittrace.config import get_settings
from audittrace.routes import _memory_tool_loop as mtl
from audittrace.routes import chat
from audittrace.routes._native_tool_calls import request_carries_marker

TEXT_A = {"type": "text", "text": "You are terse."}
TEXT_B = {"type": "text", "text": "Answer in French."}
IMAGE = {
    "type": "image_url",
    "image_url": {"url": "data:image/png;base64,iVBORw0KGgo=", "detail": "low"},
}
CASES = {
    "text-parts": [TEXT_A, TEXT_B],
    "mixed-parts": [TEXT_A, IMAGE, TEXT_B],
    "empty-list": [],
}
# The exact text the proxy has always put in front of the caller's system text.
PREAMBLE_TAIL = (
    "\n\n---\n\n"
    "**IMPORTANT: The memory context above contains ADRs, skills, "
    "and semantic search results retrieved from the memory-server. "
    "Answer questions from this context FIRST before using external "
    "tools like bash, curl, or file reads. Only use tools when the "
    "answer is not in the context above.**"
    "\n\n---\n\n## Agent Instructions\n"
)


class _Upstream:
    """Stands in for the ``httpx`` module of one route module."""

    def __init__(self, seen: list[dict[str, Any]]) -> None:
        self._seen = seen

    def __getattr__(self, name: str) -> Any:
        return getattr(httpx, name)

    def AsyncClient(self, **kwargs: Any) -> httpx.AsyncClient:  # noqa: N802 - mirrors httpx
        def handler(request: httpx.Request) -> httpx.Response:
            self._seen.append(json.loads(request.content))
            choice = {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
            return httpx.Response(200, json={"choices": [choice]})

        kwargs.pop("limits", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)


@pytest.fixture(params=["tools", "inject"])
def mode(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", request.param)
    get_settings.cache_clear()
    yield request.param
    get_settings.cache_clear()


def _post(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, system_content: Any
) -> dict[str, Any]:
    """POST one chat request; return the system message the upstream got."""
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(mtl, "httpx", _Upstream(seen))
    monkeypatch.setattr(chat, "httpx", _Upstream(seen))
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "some-model",
            "project": "AuditTrace",
            "messages": [
                {"role": "system", "content": system_content, "name": "operator"},
                {"role": "user", "content": "hello"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "ok"
    assert len(seen) == 1
    systems = [m for m in seen[0]["messages"] if m["role"] == "system"]
    assert len(systems) == 1
    assert systems[0]["name"] == "operator"
    return systems[0]


@pytest.mark.parametrize("case", sorted(CASES))
def test_list_system_content_reaches_the_upstream_as_parts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    case: str,
) -> None:
    """Red on the string concatenation, on stringifying and on dropping a part."""
    parts = CASES[case]

    content = _post(client, monkeypatch, parts)["content"]

    assert isinstance(content, list)
    added, *rest = content
    assert rest == parts  # every caller part, unchanged and in order
    assert set(added) == {"type", "text"}
    assert added["type"] == "text"
    assert added["text"].endswith(PREAMBLE_TAIL)


def test_string_system_content_stays_one_string(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Green before and after: a string is still concatenated, not split."""
    content = _post(client, monkeypatch, "You are terse.")["content"]

    assert isinstance(content, str)
    assert content.endswith(PREAMBLE_TAIL + "You are terse.")


def test_string_content_bytes_are_pinned() -> None:
    merged = chat._merge_system_message(
        [{"role": "system", "content": "You are terse."}], "MEMORY"
    )

    assert merged[0]["content"] == "MEMORY" + PREAMBLE_TAIL + "You are terse."


def test_the_caller_messages_are_not_modified() -> None:
    parts = [dict(TEXT_A)]
    messages = [{"role": "system", "content": parts}]

    chat._merge_system_message(messages, "MEMORY")

    assert messages == [{"role": "system", "content": [TEXT_A]}]
    assert messages[0]["content"] is parts
    assert parts == [TEXT_A]


def test_marker_split_over_caller_parts_is_still_found_after_the_merge() -> None:
    """Red when the caller's parts are dropped or stringified."""
    split = [
        {"type": "text", "text": "quoted: <|tools_pre"},
        {"type": "text", "text": "fix|>"},
    ]

    merged = chat._merge_system_message(
        [{"role": "system", "content": split}], "MEMORY"
    )

    assert merged[0]["content"][1:] == split
    assert request_carries_marker(merged)
