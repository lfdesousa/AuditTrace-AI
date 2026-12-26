"""APERTUS WU-A2: the measurement requests ``chat/26..31`` and the model parameter of 16 and 25.

Structural guards plus the request's own JS executed under node on fixtures. No live Bruno run here
(the live acceptance run is ADR-049 evidence).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests._bruno_blocks import _block, _code_lines, _strip_comments
from tests._bruno_node import env_vars, pre_request, run_block

COLLECTION = Path(__file__).resolve().parents[1] / "bruno" / "audittrace"
CHAT = COLLECTION / "chat"
ENV_FILES = sorted((COLLECTION / "environments").glob("*.bru"))
README = COLLECTION / "README.md"

PLAIN = CHAT / "26-chat-measure-non-stream.bru"
STREAM = CHAT / "27-chat-measure-stream.bru"
OVERSIZED = CHAT / "28-chat-measure-oversized-max-tokens.bru"
FRENCH = CHAT / "29-chat-measure-french-tasks.bru"
SEARCH = CHAT / "30-chat-measure-web-search-tool.bru"
LONG = CHAT / "31-chat-measure-long-prompt.bru"
IMAGE_PART = CHAT / "16-chat-image-part-non-stream.bru"
TOOL_CALL = CHAT / "25-chat-stream-client-tool-call.bru"

NEW = [PLAIN, STREAM, OVERSIZED, FRENCH, SEARCH, LONG]
PARAMETERISED = [IMAGE_PART, TOOL_CALL, *NEW]

DEFAULTS = {
    "chatModel": "audittrace-default",
    "chatThinking": "",
    "chatStreamUsage": "",
    "frenchTask": "1",
    "oversizedMaxTokens": "10000000",
    "longPromptMinTokens": "45000",
}


def _env(**extra: str) -> dict[str, str]:
    base = {
        "chatModel": "route-under-test",
        "chatPrompt": "Say hello.",
        "frenchTask": "1",
        "oversizedMaxTokens": "10000000",
        "longPromptRepeats": "3",
        "webSearchPrompt": "Search the population of Lausanne.",
        "toolCallPrompt": "draw",
        "imagePartData": "data:image/png;base64,AAAA",
        "imagePartPrompt": "describe",
    }
    base.update(extra)
    return base


@pytest.mark.parametrize("path", PARAMETERISED, ids=lambda p: p.name)
def test_model_comes_from_chatModel_only(path: Path) -> None:  # noqa: N802 (spec name)
    assert pre_request(path, _env())["body"]["model"] == "route-under-test"
    template = _block(path.read_text(), "body:json")
    assert '"model": "{{chatModel}}"' in template
    assert re.findall(r'"model"\s*:\s*"[^{]', template) == []
    script = _strip_comments(_block(path.read_text(), "script:pre-request"))
    assert re.findall(r'\bmodel\s*:\s*["\']', script) == []


@pytest.mark.parametrize("env", ENV_FILES, ids=lambda p: p.name)
def test_every_env_file_carries_the_measurement_defaults(env: Path) -> None:
    got = env_vars(env)
    for key, want in DEFAULTS.items():
        assert got.get(key) == want, (env.name, key)
    for key in ("webSearchPrompt", "chatPrompt", "longPromptRepeats"):
        assert got.get(key), (env.name, key)


def test_the_env_files_were_read() -> None:
    assert len(ENV_FILES) == 3, "control: an empty glob would be vacuous"


@pytest.mark.parametrize("path", NEW, ids=lambda p: p.name)
def test_each_new_request_is_a_bearer_post_listed_once(path: Path) -> None:
    text = path.read_text()
    assert _code_lines(path, "post") == [
        "url: {{baseUrl}}/v1/chat/completions",
        "body: json",
        "auth: bearer",
    ]
    assert _code_lines(path, "auth:bearer") == ["token: {{accessToken}}"]
    seq = re.search(r"^\s*seq: (\d+)$", _block(text, "meta"), re.M)
    assert seq and path.name.startswith(f"{seq[1]}-")
    assert README.read_text().count(f"`chat/{path.name}`") == 1


@pytest.mark.parametrize("path", NEW, ids=lambda p: p.name)
def test_the_json_template_has_the_keys_of_the_sent_body(path: Path) -> None:
    template = re.sub(r"\{\{(\w+)\}\}", "1", _block(path.read_text(), "body:json"))
    assert set(json.loads(template)) == set(pre_request(path, _env())["body"])


@pytest.mark.parametrize("path", NEW, ids=lambda p: p.name)
def test_a_session_id_is_the_callers_else_generated(path: Path) -> None:
    assert (
        pre_request(path, _env(chatSessionId="s-1"))["headers"]["X-Session-Id"] == "s-1"
    )
    made = pre_request(path, _env(chatSessionId=""))["headers"]["X-Session-Id"]
    assert made.startswith("bru-measure-")


def test_stream_usage_variable_adds_stream_options() -> None:
    off = pre_request(STREAM, _env(chatStreamUsage=""))["body"]
    on = pre_request(STREAM, _env(chatStreamUsage="true"))["body"]
    assert off["stream"] is True and on["stream"] is True
    assert "stream_options" not in off
    assert on["stream_options"] == {"include_usage": True}


def test_thinking_header_absent_by_default() -> None:
    for path in (PLAIN, STREAM):
        headers = pre_request(path, _env(chatThinking=""))["headers"]
        assert "X-Thinking" not in headers
        sent = pre_request(path, _env(chatThinking="deep"))["headers"]
        assert sent["X-Thinking"] == "deep"


def test_the_plain_requests_send_the_one_prompt() -> None:
    for path, stream in ((PLAIN, False), (STREAM, True)):
        body = pre_request(path, _env(chatPrompt='quotes " and \\ pass'))["body"]
        assert body["messages"] == [{"role": "user", "content": 'quotes " and \\ pass'}]
        assert body["stream"] is stream


# ---- response assertions ---------------------------------------------------------------------------

TRACE = "0123456789abcdef0123456789abcdef"


def _verdicts(
    path: Path, status: int, body: Any, env: dict[str, str] | None = None
) -> dict[str, str]:
    out = run_block(
        path,
        "tests",
        {
            "status": status,
            "body": body,
            "env": env or _env(),
            "vars": {},
            "headers": {"x-trace-id": TRACE},
        },
    )
    return {name: verdict for name, verdict in out["results"]}


def _failed(results: dict[str, str]) -> list[str]:
    assert results, "control: no assertion ran"
    return [name for name, verdict in results.items() if verdict != "pass"]


def _completion(content: str, prompt_tokens: int = 12) -> dict[str, Any]:
    return {
        "object": "chat.completion",
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 3},
    }


@pytest.mark.parametrize(
    ("content", "ok"),
    [
        ("Hello", True),
        ("<think>x</think>Hello", True),
        ("<think>Hello", False),
        ("Hello</think>", False),
        ("", False),
    ],
)
def test_the_plain_request_needs_a_visible_answer(content: str, ok: bool) -> None:
    assert (_failed(_verdicts(PLAIN, 200, _completion(content))) == []) is ok


def test_the_plain_request_needs_tokens_and_a_200() -> None:
    assert _failed(_verdicts(PLAIN, 200, _completion("hi", prompt_tokens=0)))
    assert _failed(_verdicts(PLAIN, 500, _completion("hi")))


def _sse(*deltas: dict[str, Any], usage: dict[str, int] | None = None) -> str:
    frames = [{"choices": [{"index": 0, "delta": d}]} for d in deltas]
    if usage is not None:
        frames.append({"choices": [], "usage": usage})
    return "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"


@pytest.mark.parametrize(
    ("body", "usage_on", "ok"),
    [
        (_sse({"content": "Hello"}), False, True),
        (_sse({"content": "<think>y"}), False, False),
        (_sse({"reasoning_content": "y"}), False, False),
        (_sse({"content": "Hello"}), True, False),
        (
            _sse(
                {"content": "Hello"}, usage={"prompt_tokens": 9, "completion_tokens": 1}
            ),
            True,
            True,
        ),
        (
            _sse(
                {"content": "Hello"}, usage={"prompt_tokens": 0, "completion_tokens": 0}
            ),
            True,
            False,
        ),
    ],
    ids=[
        "text",
        "thinking_only",
        "reasoning_only",
        "usage_missing",
        "usage",
        "zero_usage",
    ],
)
def test_the_stream_request_assertions(body: str, usage_on: bool, ok: bool) -> None:
    env = _env(chatStreamUsage="true" if usage_on else "")
    assert (_failed(_verdicts(STREAM, 200, body, env)) == []) is ok


@pytest.mark.parametrize(
    ("status", "body", "ok"),
    [
        (
            400,
            {
                "error": {
                    "message": "maximum context length is 65536 tokens",
                    "code": 400,
                }
            },
            True,
        ),
        (400, {"error": {"message": "max_tokens is too large", "code": 400}}, False),
        (200, _completion("hi"), False),
        (500, {"error": {"message": "limit 65536", "code": 500}}, False),
        (400, {"detail": "bad"}, False),
    ],
)
def test_the_oversized_request_wants_a_4xx_that_names_the_limit(
    status: int, body: Any, ok: bool
) -> None:
    assert (_failed(_verdicts(OVERSIZED, status, body)) == []) is ok


def test_the_oversized_request_sends_the_configured_max_tokens() -> None:
    body = pre_request(OVERSIZED, _env(oversizedMaxTokens="123456"))["body"]
    assert body["max_tokens"] == 123456
    assert body["stream"] is False


@pytest.mark.parametrize("bad", ["", "0", "-1", "abc", "1.5"])
def test_a_bad_max_tokens_is_refused(bad: str) -> None:
    out = run_block(
        OVERSIZED,
        "script:pre-request",
        {"status": 0, "body": "", "env": _env(oversizedMaxTokens=bad), "vars": {}},
        check=False,
    )
    assert "oversizedMaxTokens" in out.get("error", "")


# ---- the French tasks --------------------------------------------------------------------------------


def test_the_five_french_tasks_are_distinct_and_fixed() -> None:
    texts = [
        pre_request(FRENCH, _env(frenchTask=str(n)))["body"]["messages"][0]["content"]
        for n in range(1, 6)
    ]
    assert len(set(texts)) == 5
    for text in texts:
        assert len(text) > 80
    markers = ["communiqué de presse", "brief", "slogan", "réclamation", "Corrige"]
    for text, marker in zip(texts, markers, strict=True):
        assert marker in text


@pytest.mark.parametrize("bad", ["", "0", "6", "one", "1.5"])
def test_an_unknown_french_task_is_refused(bad: str) -> None:
    out = run_block(
        FRENCH,
        "script:pre-request",
        {"status": 0, "body": "", "env": _env(frenchTask=bad), "vars": {}},
        check=False,
    )
    assert "frenchTask" in out.get("error", "")


def test_the_french_answer_must_be_visible() -> None:
    assert _failed(_verdicts(FRENCH, 200, _completion("Bonjour"))) == []
    assert _failed(_verdicts(FRENCH, 200, _completion("<think>a")))


@pytest.mark.parametrize(
    "path", [PLAIN, STREAM, FRENCH, SEARCH, LONG], ids=lambda p: p.name
)
def test_generating_requests_leave_room_for_a_reasoning_model(path: Path) -> None:
    # Measured on the laptop 2026-12-26 (audit row 55528): at 2048 the thinking model spent
    # the whole budget inside <think> and answered nothing visible (finish_reason=length).
    body = pre_request(path, _env())["body"]
    assert body["max_tokens"] == 8192
    assert '"max_tokens": 8192' in _block(path.read_text(), "body:json")
