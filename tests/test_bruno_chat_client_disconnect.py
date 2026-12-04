"""#492 -- structural guards for Bruno ``chat/23`` (client aborts mid-stream) and ``chat/24``.

No live Bruno run here (the live run is ADR-049 evidence, run against the deployed
candidate). Both requests are PARSED, in the manner of ``tests/test_bruno_chat_unknown_part.py``:

* ``seq`` 23 and 24, each unique in ``chat/``; chat/23 posts a STREAMED chat request and chat/24
  reads ``/interactions`` filtered by the session id;
* chat/23 sets a request-level ``timeout`` short enough to cut a real stream (a positive number
  of at most 5000 ms), and sends the per-run session id header and stashes it for chat/24;
* chat/24 asserts exactly one row, ``failed`` and ``client_disconnected`` (the value is the one
  the service emits: read from ``audittrace.routes.chat``), and stashes the ids;
* the environment variables the pair reads are defined, with identical defaults, in EVERY
  environment file; the README lists both.
"""

from __future__ import annotations

import re
from pathlib import Path

from audittrace.routes.chat import FAILURE_CLIENT_DISCONNECTED
from tests.test_bruno_chat_image_part import (
    ENV_FILES,
    _block,
    _code_lines,
    _env_vars,
    _seq,
)

COLLECTION = Path(__file__).resolve().parents[1] / "bruno" / "audittrace"
CHAT = COLLECTION / "chat"
DISCONNECT = CHAT / "23-chat-stream-client-disconnect.bru"
READBACK = CHAT / "24-audit-client-disconnect-row.bru"
README = COLLECTION / "README.md"
ENV_NAMES = ("disconnectPrompt", "disconnectSessionId")


def test_the_environment_files_were_read() -> None:
    assert len(ENV_FILES) >= 3, (
        "control: an empty glob would make the env tests vacuous"
    )


def test_seqs_are_23_and_24_and_unique_in_chat() -> None:
    for path, seq in ((DISCONNECT, 23), (READBACK, 24)):
        assert _seq(path) == seq
        assert [p.name for p in sorted(CHAT.glob("*.bru")) if _seq(p) == seq] == [
            path.name
        ]


def test_disconnect_request_posts_a_streamed_chat_turn() -> None:
    text = DISCONNECT.read_text()
    assert _code_lines(text, "post") == [
        "url: {{baseUrl}}/v1/chat/completions",
        "body: json",
        "auth: bearer",
    ]
    assert '"stream": true' in _block(text, "body:json")
    assert "stream: true" in _block(text, "script:pre-request")


def test_disconnect_request_timeout_is_short_and_positive() -> None:
    settings = _code_lines(DISCONNECT.read_text(), "settings")
    assert len(settings) == 1
    m = re.fullmatch(r"timeout: (\d+)", settings[0])
    assert m, settings
    assert 0 < int(m.group(1)) <= 5000


def test_disconnect_request_sets_and_stashes_the_session_id() -> None:
    code = "\n".join(_code_lines(DISCONNECT.read_text(), "script:pre-request"))
    assert 'req.setHeader("X-Session-Id", sid);' in code
    assert 'bru.setVar("disconnectSessionId", sid);' in code
    assert 'bru.getEnvVar("disconnectSessionId")' in code
    assert '"bru-disconnect-" + Date.now()' in code  # unique per run


def test_disconnect_request_docs_say_a_timeout_is_expected() -> None:
    docs = _block(DISCONNECT.read_text(), "docs")
    assert "EXPECTED TO END IN A CLIENT TIMEOUT" in docs


def test_readback_filters_on_the_session_id_and_is_authenticated() -> None:
    text = READBACK.read_text()
    assert _code_lines(text, "get") == [
        "url: {{baseUrl}}/interactions?session_id={{disconnectSessionId}}&limit=5",
        "body: none",
        "auth: bearer",
    ]
    assert _code_lines(text, "auth:bearer") == ["token: {{accessToken}}"]


def test_readback_asserts_the_exact_failed_client_disconnected_row() -> None:
    code = _code_lines(READBACK.read_text(), "tests")
    assert FAILURE_CLIENT_DISCONNECTED == "client_disconnected"
    for line in (
        'expect(rows).to.be.an("array").with.lengthOf(1);',
        'expect(r.status).to.equal("failed");',
        'expect(r.failure_class).to.equal("client_disconnected");',
        "expect(r.trace_id).to.match(/^[0-9a-f]{32}$/);",
        'bru.setVar("disconnectInteractionId", String(r.id));',
        'bru.setVar("disconnectTraceId", r.trace_id);',
        "expect(res.getStatus()).to.equal(200);",
    ):
        assert line in code, line
    # chained (runtime var) or standalone (--env-var) session id, never vacuous
    assert (
        'const sessionId = bru.getVar("disconnectSessionId") || '
        'bru.getEnvVar("disconnectSessionId");'
    ) in code


def test_env_defaults_defined_and_identical_in_every_environment() -> None:
    per_env = [_env_vars(p) for p in ENV_FILES]
    for name in ENV_NAMES:
        values = {v[name] for v in per_env if name in v}
        assert len([v for v in per_env if name in v]) == len(per_env), name
        assert len(values) == 1, (name, values)
    assert _env_vars(ENV_FILES[0])["disconnectSessionId"] == ""
    assert _env_vars(ENV_FILES[0])["disconnectPrompt"]


def test_every_env_var_the_requests_read_is_one_of_the_two() -> None:
    code = DISCONNECT.read_text() + READBACK.read_text()
    assert set(re.findall(r'getEnvVar\("(\w+)"\)', code)) == set(ENV_NAMES)


def test_readme_lists_both_requests() -> None:
    text = README.read_text()
    assert DISCONNECT.name in text
    assert READBACK.name in text
