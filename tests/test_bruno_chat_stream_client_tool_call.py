"""F32 -- guards for Bruno ``chat/25`` (streamed chat offering the console image tool) and
``images/01`` (the image call built from the merged tool-call arguments).

The two requests are the API-level proof of F32: a streamed ``delta.tool_calls`` item carries an
integer ``index`` (OpenAI chunk schema), so a client that merges chunks by index (LibreChat /
LangChain agents) keeps the call and can then call ``POST /v1/images/generations``.

No live Bruno run here (the live run is ADR-049 evidence, run by the orchestrator). Instead:

* the request files are PARSED (route, auth, seq, env variables, README row);
* the tool the request offers is compared with the fork's ``audittrace_image`` definition
  (LibreChat fork at tag ``audittrace-v1.37.0``: ``packages/api/src/tools/registry/definitions.ts:358``
  and ``auditTraceImage.ts``, prompt limit 400, no ``maxLength``);
* the JS of each ``tests {}`` / ``script:pre-request`` block is EXECUTED under node with Bruno's
  globals stubbed, on fixture SSE bodies and fixture responses, so the assertions are shown to go
  RED on a stream WITHOUT ``index`` and on the wrong error shape. node is a hard requirement
  (zero-skip policy): its absence FAILS these tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests._bruno_blocks import _block, _code_lines, _strip_comments

COLLECTION = Path(__file__).resolve().parents[1] / "bruno" / "audittrace"
CHAT_REQ = COLLECTION / "chat" / "25-chat-stream-client-tool-call.bru"
IMAGES_REQ = COLLECTION / "images" / "01-generations-from-tool-call.bru"
README = COLLECTION / "README.md"
ENV_FILES = sorted((COLLECTION / "environments").glob("*.bru"))

#: The fork's tool, verbatim (see the module docstring for the file:line citations).
FORK_TOOL = {
    "type": "function",
    "function": {
        "name": "audittrace_image",
        "description": (
            "Generate an image from a text description. Create one image per call, "
            'and do not repeat the description outside the "prompt" field. The prompt '
            "must be at most 400 characters (about 57 words, two or three short sentences)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": (
                        "A detailed text description of the image to generate, "
                        "in English, at most 400 characters (about 57 words, two or "
                        "three short sentences)."
                    ),
                }
            },
            "required": ["prompt"],
        },
    },
}

ENV_DEFAULTS = {
    "chatModel": "audittrace-default",
    "toolCallPrompt": "Generate an image of a mountain lake at sunrise.",
    "imagesExpect": "upstream-down",
    "imagesFallbackPrompt": "A mountain lake at sunrise, photograph.",
    "imagesModel": "flux",
}

_NODE_HARNESS = r"""
const results = [];
const test = (name, fn) => {
  try { fn(); results.push([name, "pass"]); }
  catch (e) { results.push([name, "fail: " + e.message]); }
};
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const expect = (actual, msg) => {
  const fail = (what) => { throw new Error((msg ? msg + ": " : "") + what); };
  const api = {
    equal: (want) => { if (actual !== want) fail("expected " + JSON.stringify(actual) + " to equal " + JSON.stringify(want)); },
    match: (re) => { if (!re.test(String(actual))) fail("expected " + JSON.stringify(actual) + " to match " + re); },
    deep: { equal: (want) => { if (!same(actual, want)) fail("expected " + JSON.stringify(actual) + " to deep-equal " + JSON.stringify(want)); } },
  };
  api.to = api;
  api.to.deep = api.deep;
  return api;
};
const fx = JSON.parse(process.env.FIXTURE);
const env = fx.env || {};
const vars = Object.assign({}, fx.vars || {});
const sent = { body: null, headers: {} };
const res = { getStatus: () => fx.status, getBody: () => fx.body, getHeader: (k) => (fx.headers || {})[k] };
const req = { setBody: (b) => { sent.body = b; }, setHeader: (k, v) => { sent.headers[k] = v; } };
const bru = {
  getEnvVar: (k) => env[k],
  getVar: (k) => vars[k],
  setVar: (k, v) => { vars[k] = v; },
};
%s
console.log(JSON.stringify({ results: results, vars: vars, sent: sent }));
"""


def _run(block_name: str, path: Path, fixture: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    assert node is not None, "node is required to execute the Bruno JS"
    body = _block(path.read_text(), block_name)
    assert body, f"{path.name} has no {block_name} block"
    proc = subprocess.run(  # noqa: S603
        [node, "-e", _NODE_HARNESS % body],
        env={**os.environ, "FIXTURE": json.dumps(fixture)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    out: dict[str, Any] = json.loads(proc.stdout)
    return out


def _results(out: dict[str, Any]) -> dict[str, str]:
    return {name: verdict for name, verdict in out["results"]}


def _only(results: dict[str, str], fragment: str) -> str:
    hits = [v for k, v in results.items() if fragment in k]
    assert len(hits) == 1, (fragment, list(results))
    return hits[0]


# --------------------------------------------------------------------- fixtures (SSE)
def _item(index: int | None, **fn: str) -> dict[str, Any]:
    item: dict[str, Any] = {"id": "call_1", "type": "function", "function": fn}
    if index is not None:
        item["index"] = index
    return item


def _frame(delta: dict[str, Any]) -> str:
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}) + "\n\n"


def _sse(*deltas: dict[str, Any]) -> str:
    return "".join(_frame(d) for d in deltas) + "data: [DONE]\n\n"


WHOLE = _item(0, name="audittrace_image", arguments='{"prompt": "a mountain lake"}')


def _chat_fixture(sse: str, status: int = 200) -> dict[str, Any]:
    return {"status": status, "body": sse, "env": {}, "vars": {}}


# --------------------------------------------------------------------- static structure
def test_the_environment_files_were_read() -> None:
    assert len(ENV_FILES) >= 3, (
        "control: an empty glob would make the env tests vacuous"
    )


def test_the_request_files_exist() -> None:
    assert CHAT_REQ.is_file()
    assert IMAGES_REQ.is_file()


def _seq(path: Path) -> int:
    m = re.search(r"^\s*seq: (\d+)$", _block(path.read_text(), "meta"), re.M)
    assert m, path.name
    return int(m.group(1))


def test_seqs_are_unique_in_their_folders() -> None:
    assert _seq(CHAT_REQ) == 25
    assert [p.name for p in CHAT_REQ.parent.glob("*.bru") if _seq(p) == 25] == [
        CHAT_REQ.name
    ]
    assert _seq(IMAGES_REQ) == 1
    assert [p.name for p in IMAGES_REQ.parent.glob("*.bru")] == [IMAGES_REQ.name]


@pytest.mark.parametrize(
    ("path", "url"),
    [
        (CHAT_REQ, "url: {{baseUrl}}/v1/chat/completions"),
        (IMAGES_REQ, "url: {{baseUrl}}/v1/images/generations"),
    ],
)
def test_each_posts_to_its_route_with_the_access_token(path: Path, url: str) -> None:
    assert _code_lines(path, "post") == [url, "body: json", "auth: bearer"]
    assert _code_lines(path, "auth:bearer") == ["token: {{accessToken}}"]


@pytest.mark.parametrize("env", ENV_FILES, ids=lambda p: p.name)
def test_every_env_file_carries_the_documented_defaults(env: Path) -> None:
    got: dict[str, str] = {}
    for raw in _block(env.read_text(), "vars").splitlines():
        key, sep, value = raw.strip().partition(":")
        if sep:
            got[key.strip()] = value.strip()
    for key, want in ENV_DEFAULTS.items():
        assert got.get(key) == want, (env.name, key)
    assert got.get("toolCallSessionId", None) == "", env.name


def test_the_env_vars_the_requests_read_are_exactly_the_documented_ones() -> None:
    chat = _strip_comments(_block(CHAT_REQ.read_text(), "script:pre-request"))
    images = _strip_comments(_block(IMAGES_REQ.read_text(), "script:pre-request"))
    images += _strip_comments(_block(IMAGES_REQ.read_text(), "tests"))
    assert set(re.findall(r'bru\.getEnvVar\("(\w+)"\)', chat)) == {
        "chatModel",
        "toolCallPrompt",
        "toolCallSessionId",
    }
    assert set(re.findall(r'bru\.getEnvVar\("(\w+)"\)', images)) == {
        "imagesExpect",
        "imagesFallbackPrompt",
        "imagesModel",
    }
    chat_tests = _strip_comments(_block(CHAT_REQ.read_text(), "tests"))
    assert set(re.findall(r'bru\.setVar\("(\w+)"', chat + chat_tests)) == {
        "toolCallSessionId",
        "toolCallArguments",
    }
    assert set(re.findall(r'bru\.getVar\("(\w+)"\)', images)) == {
        "toolCallArguments",
        "toolCallSessionId",
    }
    assert set(
        re.findall(r'bru\.setVar\("(\w+)"', _block(IMAGES_REQ.read_text(), "tests"))
    ) == {"imagesTraceId"}


def test_the_readme_lists_each_request_once_as_a_whole_token() -> None:
    text = README.read_text()
    assert text.count("`chat/25-chat-stream-client-tool-call.bru`") == 1
    assert text.count("`images/01-generations-from-tool-call.bru`") == 1


# --------------------------------------------------------------------- the offered tool
def test_the_json_body_template_offers_exactly_the_forks_tool() -> None:
    template = _block(CHAT_REQ.read_text(), "body:json")
    template = re.sub(r"\{\{(\w+)\}\}", "x", template)
    body = json.loads(template)
    assert body["tools"] == [FORK_TOOL]
    assert body["tool_choice"] == "auto"
    assert body["stream"] is True
    assert (
        body["model"] == "x"
    )  # the template holds {{chatModel}}, rendered to "x" above
    assert '"model": "{{chatModel}}"' in _block(CHAT_REQ.read_text(), "body:json")


def test_the_pre_request_script_sends_exactly_the_forks_tool() -> None:
    out = _run(
        "script:pre-request",
        CHAT_REQ,
        {
            "status": 0,
            "body": "",
            "env": {"toolCallPrompt": "p", "chatModel": "rig-route"},
            "vars": {},
        },
    )
    sent = out["sent"]["body"]
    assert sent["tools"] == [FORK_TOOL]
    assert sent["tool_choice"] == "auto"
    assert sent["stream"] is True
    assert sent["model"] == "rig-route"
    assert sent["messages"] == [{"role": "user", "content": "p"}]


def test_the_session_id_is_the_callers_else_generated_and_stashed() -> None:
    given = _run(
        "script:pre-request",
        CHAT_REQ,
        {"status": 0, "body": "", "env": {"toolCallSessionId": "sid-1"}, "vars": {}},
    )
    assert given["sent"]["headers"]["X-Session-Id"] == "sid-1"
    assert given["vars"]["toolCallSessionId"] == "sid-1"
    made = _run(
        "script:pre-request",
        CHAT_REQ,
        {"status": 0, "body": "", "env": {"toolCallSessionId": ""}, "vars": {}},
    )
    sid = made["sent"]["headers"]["X-Session-Id"]
    assert sid.startswith("bru-tool-call-st-")
    assert made["vars"]["toolCallSessionId"] == sid


# --------------------------------------------------------------------- chat/25 tests {}
CHAT_TESTS = {
    "status": "HTTP 200",
    "present": "at least one delta.tool_calls item",
    "role": "the delta.tool_calls frame carries role assistant",
    "index": "every delta.tool_calls item carries an integer index",
    "merge": "merging the chunks by index reconstructs",
}


def _chat_run(sse: str, status: int = 200) -> tuple[dict[str, str], dict[str, Any]]:
    out = _run("tests", CHAT_REQ, _chat_fixture(sse, status))
    return _results(out), out["vars"]


def test_a_stream_with_indexed_whole_call_is_green_and_stashes_the_arguments() -> None:
    results, vars_ = _chat_run(
        _sse({"role": "assistant"}, {"role": "assistant", "tool_calls": [WHOLE]})
    )
    assert set(results) == set(
        k for k in results if any(f in k for f in CHAT_TESTS.values())
    )
    for fragment in CHAT_TESTS.values():
        assert _only(results, fragment) == "pass", (fragment, results)
    assert json.loads(vars_["toolCallArguments"]) == {"prompt": "a mountain lake"}


def test_the_same_stream_without_index_is_red_on_index_and_on_the_merge() -> None:
    """The neuter: this is the pre-F32 stream. Without the index assertion (or with a
    merge that does not need an index) these two would pass."""
    bare = _item(None, name="audittrace_image", arguments='{"prompt": "x"}')
    results, vars_ = _chat_run(_sse({"tool_calls": [bare]}))
    assert _only(results, CHAT_TESTS["present"]) == "pass"
    assert _only(results, CHAT_TESTS["index"]).startswith("fail:")
    assert _only(results, CHAT_TESTS["merge"]).startswith("fail:")
    assert "toolCallArguments" not in vars_


def test_a_role_less_tool_calls_frame_is_red_on_the_role_only() -> None:
    """The neuter of the F32 part-2 guard: the pre-fix proxy stream (indexed, role-less)."""
    results, _ = _chat_run(_sse({"tool_calls": [WHOLE]}))
    assert _only(results, CHAT_TESTS["role"]).startswith("fail:")
    assert _only(results, CHAT_TESTS["index"]) == "pass"
    assert _only(results, CHAT_TESTS["merge"]) == "pass"


@pytest.mark.parametrize("role", ["user", "", None])
def test_a_wrong_role_on_the_tool_calls_frame_is_red(role: Any) -> None:
    results, _ = _chat_run(_sse({"role": role, "tool_calls": [WHOLE]}))
    assert _only(results, CHAT_TESTS["role"]).startswith("fail:")


def test_one_role_less_tool_calls_frame_among_good_ones_is_red() -> None:
    other = _item(1, name="read_file", arguments="{}")
    results, _ = _chat_run(
        _sse(
            {"role": "assistant", "tool_calls": [WHOLE]},
            {"tool_calls": [other]},
        )
    )
    assert _only(results, CHAT_TESTS["role"]).startswith("fail:")


@pytest.mark.parametrize("bad", ["0", 0.5, None, True])
def test_a_non_integer_index_is_red(bad: Any) -> None:
    item = _item(0, name="audittrace_image", arguments='{"prompt": "x"}')
    item["index"] = bad
    results, _ = _chat_run(_sse({"tool_calls": [item]}))
    assert _only(results, CHAT_TESTS["index"]).startswith("fail:")


def test_one_unindexed_item_among_indexed_ones_is_red() -> None:
    other = _item(1, name="read_file", arguments="{}")
    bare = _item(None, name="x", arguments="{}")
    results, _ = _chat_run(_sse({"tool_calls": [WHOLE, other]}, {"tool_calls": [bare]}))
    assert _only(results, CHAT_TESTS["index"]).startswith("fail:")


def test_no_tool_call_at_all_is_red_not_vacuously_green() -> None:
    results, _ = _chat_run(_sse({"content": "I cannot draw."}))
    assert _only(results, CHAT_TESTS["present"]).startswith("fail:")
    assert _only(results, CHAT_TESTS["index"]).startswith("fail:")
    assert _only(results, CHAT_TESTS["merge"]).startswith("fail:")


def test_fragmented_chunks_merge_by_index_into_name_and_arguments() -> None:
    first = _item(0, name="audittrace_image", arguments='{"prom')
    second = {"index": 0, "function": {"arguments": 'pt": "a lake"}'}}
    results, vars_ = _chat_run(_sse({"tool_calls": [first]}, {"tool_calls": [second]}))
    assert _only(results, CHAT_TESTS["merge"]) == "pass"
    assert json.loads(vars_["toolCallArguments"]) == {"prompt": "a lake"}


@pytest.mark.parametrize(
    "arguments",
    ['{"prompt": ""}', '{"prompt": "   "}', "{}", "not json", '{"prompt": 3}'],
)
def test_arguments_without_a_non_empty_prompt_are_red(arguments: str) -> None:
    item = _item(0, name="audittrace_image", arguments=arguments)
    results, vars_ = _chat_run(_sse({"tool_calls": [item]}))
    assert _only(results, CHAT_TESTS["merge"]).startswith("fail:")
    assert "toolCallArguments" not in vars_


def test_another_tool_name_is_red() -> None:
    item = _item(0, name="read_file", arguments='{"prompt": "x"}')
    results, _ = _chat_run(_sse({"tool_calls": [item]}))
    assert _only(results, CHAT_TESTS["merge"]).startswith("fail:")


def test_a_non_200_status_is_red() -> None:
    results, _ = _chat_run(_sse({"tool_calls": [WHOLE]}), status=500)
    assert _only(results, CHAT_TESTS["status"]).startswith("fail:")


# --------------------------------------------------------------------- images/01
B64 = "iVBORw0KGgo="
DEAD_BODY = {
    "error": {
        "message": "The image upstream cannot be reached.",
        "type": "api_error",
        "param": None,
        "code": "images_upstream_error",
        "status": 502,
    }
}
OK_BODY = {"created": 1, "data": [{"b64_json": B64}]}
TRACE = "0123456789abcdef0123456789abcdef"


def _images_run(
    mode: str,
    status: int,
    body: Any,
    *,
    trace: str | None = TRACE,
) -> dict[str, str]:
    fixture = {
        "status": status,
        "body": body,
        "env": {"imagesExpect": mode},
        "vars": {},
        "headers": {"x-trace-id": trace},
    }
    return _results(_run("tests", IMAGES_REQ, fixture))


IMAGES_TESTS = {
    "status": "exact status",
    "body": "exact body",
    "trace": "X-Trace-Id",
}


def test_upstream_down_mode_accepts_exactly_the_502_envelope() -> None:
    results = _images_run("upstream-down", 502, DEAD_BODY)
    for fragment in IMAGES_TESTS.values():
        assert _only(results, fragment) == "pass", (fragment, results)


@pytest.mark.parametrize("status", [500, 501, 503, 504, 200, 400])
def test_upstream_down_mode_refuses_any_other_status(status: int) -> None:
    results = _images_run("upstream-down", status, DEAD_BODY)
    assert _only(results, IMAGES_TESTS["status"]).startswith("fail:")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e.update(code="images_not_configured"),
        lambda e: e.update(message="other"),
        lambda e: e.update(type="invalid_request_error"),
        lambda e: e.update(status=500),
        lambda e: e.update(param="x"),
        lambda e: e.update(extra="x"),
        lambda e: e.pop("param"),
    ],
)
def test_upstream_down_mode_compares_the_whole_error_object(mutate: Any) -> None:
    body = json.loads(json.dumps(DEAD_BODY))
    mutate(body["error"])
    results = _images_run("upstream-down", 502, body)
    assert _only(results, IMAGES_TESTS["body"]).startswith("fail:")


def test_ok_mode_accepts_200_with_a_non_empty_b64_image() -> None:
    results = _images_run("ok", 200, OK_BODY)
    for fragment in IMAGES_TESTS.values():
        assert _only(results, fragment) == "pass", (fragment, results)


@pytest.mark.parametrize(
    "body",
    [
        {"created": 1, "data": []},
        {"created": 1, "data": [{"b64_json": ""}]},
        {"created": 1, "data": [{"url": "https://x"}]},
        DEAD_BODY,
    ],
)
def test_ok_mode_refuses_a_body_without_an_image(body: Any) -> None:
    results = _images_run("ok", 200, body)
    assert _only(results, IMAGES_TESTS["body"]).startswith("fail:")


def test_ok_mode_refuses_the_dead_upstream_status() -> None:
    results = _images_run("ok", 502, DEAD_BODY)
    assert _only(results, IMAGES_TESTS["status"]).startswith("fail:")


@pytest.mark.parametrize("trace", [None, "short", "0123456789ABCDEF0123456789abcdef"])
def test_a_missing_or_malformed_trace_id_is_red(trace: str | None) -> None:
    results = _images_run("upstream-down", 502, DEAD_BODY, trace=trace)
    assert _only(results, IMAGES_TESTS["trace"]).startswith("fail:")


def test_the_trace_id_is_stashed() -> None:
    out = _run(
        "tests",
        IMAGES_REQ,
        {
            "status": 502,
            "body": DEAD_BODY,
            "env": {"imagesExpect": "upstream-down"},
            "vars": {},
            "headers": {"x-trace-id": TRACE},
        },
    )
    assert out["vars"]["imagesTraceId"] == TRACE


def test_an_unknown_mode_is_refused_in_the_pre_request_script() -> None:
    node = shutil.which("node")
    assert node is not None
    body = _block(IMAGES_REQ.read_text(), "script:pre-request")
    fixture = {
        "status": 0,
        "body": "",
        "env": {"imagesExpect": "whatever", "imagesFallbackPrompt": "p"},
        "vars": {},
    }
    proc = subprocess.run(  # noqa: S603
        [node, "-e", _NODE_HARNESS % body],
        env={**os.environ, "FIXTURE": json.dumps(fixture)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0
    assert "imagesExpect" in proc.stderr


def _images_pre(env: dict[str, str], vars_: dict[str, str]) -> dict[str, Any]:
    full_env = {
        "imagesExpect": "upstream-down",
        "imagesFallbackPrompt": "fallback",
        "imagesModel": "flux",
        **env,
    }
    out = _run(
        "script:pre-request",
        IMAGES_REQ,
        {"status": 0, "body": "", "env": full_env, "vars": vars_},
    )
    sent: dict[str, Any] = out["sent"]
    return sent


def test_the_body_uses_the_merged_tool_arguments_in_the_forks_request_shape() -> None:
    sent = _images_pre({}, {"toolCallArguments": '{"prompt": "from the tool call"}'})
    assert sent["body"] == {
        "model": "flux",
        "prompt": "from the tool call",
        "n": 1,
        "size": "1024x1024",
        "response_format": "b64_json",
    }


def test_the_body_falls_back_to_the_env_prompt_without_stashed_arguments() -> None:
    sent = _images_pre({}, {})
    assert sent["body"]["prompt"] == "fallback"


def test_the_session_id_of_the_chat_turn_is_forwarded_when_present() -> None:
    sent = _images_pre({}, {"toolCallSessionId": "sid-9"})
    assert sent["headers"] == {"X-Session-Id": "sid-9"}
    assert _images_pre({}, {})["headers"] == {}


def test_the_json_body_template_has_the_same_keys_as_the_script_body() -> None:
    template = re.sub(
        r"\{\{(\w+)\}\}", "x", _block(IMAGES_REQ.read_text(), "body:json")
    )
    assert set(json.loads(template)) == set(_images_pre({}, {})["body"])
