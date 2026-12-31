"""#492 -- Bruno ``chat/23`` (client cuts a stream AFTER content) and ``chat/24`` (audit read-back).

r1 shipped a request-level ``timeout`` as the cut. That is an IDLE timeout (axios
``req.setTimeout``): a stream that keeps sending is never cut by it. r2 makes the cut in the
request's pre-request script, which opens the stream with ``bru.sendRequest``, reads until the
first frame whose delta carries content, destroys the connection and skips the request's own
HTTP step.

Two layers here:

* STRUCTURAL: both requests are parsed (as in ``tests/test_bruno_chat_unknown_part.py``): seqs,
  the pinned script lines, no ``settings`` timeout, the ``--sandbox=developer`` requirement in the
  docs and the README, the env vars defined identically in every environment file.
* BEHAVIOURAL: the pre-request script is EXECUTED under node (Bruno's ``bru`` stubbed; its
  ``sendRequest`` is real node ``http`` returning a live stream, as axios does) against REAL local
  servers on 127.0.0.1: one that keeps streaming content, one that sends headers and then stays
  silent, one that never answers, one that ends without content, one that answers 401. The
  streaming server proves the cut lands after content and that the socket is really closed from
  the client side; the silent ones prove the script fails loudly instead of hanging or passing.
  No test asserts a wall-clock bound: the servers have a frame ceiling, and the proof is
  structural (the server saw the client leave, the script reported the kind of cut).

node is a hard requirement (zero-skip policy): its absence FAILS these tests.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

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
ENV_NAMES = ("disconnectPrompt", "disconnectSessionId", "disconnectFirstContentMs")
FAKE_TOKEN = "tok-not-a-real-token-492"  # noqa: S105  (a marker, never a credential)
FRAME_CEILING = (
    2000  # streaming server gives up after this many frames (liveness bound)
)
WAIT_S = 60  # ceiling for "the server saw the client leave"; never asserted as a bound


def test_the_environment_files_were_read() -> None:
    assert len(ENV_FILES) >= 3, (
        "control: an empty glob would make the env tests vacuous"
    )


# ---------------------------------------------------------------- structural


def test_seqs_are_23_and_24_and_unique_in_chat() -> None:
    for path, seq in ((DISCONNECT, 23), (READBACK, 24)):
        assert _seq(path) == seq
        assert [p.name for p in sorted(CHAT.glob("*.bru")) if _seq(p) == seq] == [
            path.name
        ]


def test_disconnect_request_is_a_streamed_chat_turn_with_no_timeout_setting() -> None:
    text = DISCONNECT.read_text()
    assert _code_lines(text, "post") == [
        "url: {{baseUrl}}/v1/chat/completions",
        "body: json",
        "auth: bearer",
    ]
    assert '"stream": true' in _block(text, "body:json")
    assert "stream: true," in _block(text, "script:pre-request")
    # r1 B1: a `settings { timeout }` is an idle timeout and cannot cut a live stream
    assert _block(text, "settings") == ""


def test_disconnect_script_pins_the_cut_mechanism_lines() -> None:
    code = "\n".join(_code_lines(DISCONNECT.read_text(), "script:pre-request"))
    for line in (
        "resp = await bru.sendRequest({",
        'responseType: "stream",',
        'if (payload === "[DONE]") { finish("stream_ended_before_content"); return; }',
        'if (choice && choice.delta && typeof choice.delta.content === "string" '
        "&& choice.delta.content.length > 0) {",
        'finish("cut_after_content");',
        "stream.destroy();",
        "bru.runner.skipRequest();",
        'bru.setVar("disconnectCutKind", outcome.kind);',
        'bru.setVar("disconnectCutBytes", String(outcome.bytes));',
        'bru.setVar("disconnectCutFrames", String(outcome.frames));',
    ):
        assert line in code, line
    assert '"X-Session-Id": sid' in code
    assert 'bru.setVar("disconnectSessionId", sid);' in code
    assert 'bru.getEnvVar("disconnectSessionId")' in code
    assert '"bru-disconnect-" + Date.now()' in code  # unique per run
    # the error object carries the request headers (the token): never stringified
    assert "String(e)" not in code
    assert "JSON.stringify(e" not in code


def test_disconnect_docs_and_readme_state_the_developer_sandbox() -> None:
    docs = _block(DISCONNECT.read_text(), "docs")
    assert "--sandbox=developer" in docs
    assert "idle timeout" in docs
    readme_row = next(
        ln for ln in README.read_text().splitlines() if DISCONNECT.name in ln
    )
    assert "--sandbox=developer" in readme_row
    assert "idle timeout" in readme_row
    assert READBACK.name in README.read_text()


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
        # r1 A1: both lines were unguarded (deleting either left the suite green)
        "expect(rows[0].session_id).to.equal(sessionId);",
        'expect(sessionId).to.be.a("string").and.not.empty;',
        'expect(r.status).to.equal("failed");',
        'expect(r.failure_class).to.equal("client_disconnected");',
        "expect(r.trace_id).to.match(/^[0-9a-f]{32}$/);",
        'bru.setVar("disconnectInteractionId", String(r.id));',
        'bru.setVar("disconnectTraceId", r.trace_id);',
        "expect(res.getStatus()).to.equal(200);",
    ):
        assert line in code, line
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
    first = _env_vars(ENV_FILES[0])
    assert first["disconnectSessionId"] == ""
    assert first["disconnectPrompt"]
    assert int(first["disconnectFirstContentMs"]) > 0


def test_every_env_var_the_requests_read_is_one_of_the_three() -> None:
    code = DISCONNECT.read_text() + READBACK.read_text()
    read = set(re.findall(r'getEnvVar\("(\w+)"\)', code))
    # baseUrl / accessToken come from the environment + the collection's bridge
    # and the route name every chat request takes (I3)
    assert read - {"baseUrl", "accessToken"} == set(ENV_NAMES) | {"chatModel"}


# --------------------------------------------------------------- behavioural


@dataclass
class _Seen:
    """What a local server observed (written by its handler thread)."""

    headers: dict[str, str] = field(default_factory=dict)
    frames_sent: int = 0
    client_left: threading.Event = field(default_factory=threading.Event)
    ceiling_hit: bool = False


def _frame(delta: dict[str, str]) -> bytes:
    return b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode() + b"\n\n"


def _client_left(handler: BaseHTTPRequestHandler) -> bool:
    """True once the peer has closed (EOF readable on the socket)."""
    readable, _, _ = select.select([handler.connection], [], [], 0)
    if not readable:
        return False
    try:
        return handler.connection.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def _make_handler(mode: str, seen: _Seen) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _headers_out(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            seen.headers = {k.lower(): v for k, v in self.headers.items()}
            try:
                self._respond()
            except (BrokenPipeError, ConnectionResetError):
                seen.client_left.set()

        def _respond(self) -> None:
            if mode == "unauthorized":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif mode == "stream":
                self._headers_out()
                self.wfile.write(_frame({"role": "assistant"}))
                self.wfile.flush()
                seen.frames_sent = 1
                while seen.frames_sent < FRAME_CEILING:
                    self.wfile.write(_frame({"content": f"tok{seen.frames_sent} "}))
                    self.wfile.flush()
                    seen.frames_sent += 1
                    time.sleep(0.002)
                seen.ceiling_hit = True
            elif mode == "no_content":
                self._headers_out()
                self.wfile.write(_frame({"role": "assistant"}))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            elif mode in ("silent_after_headers", "never_answers"):
                if mode == "silent_after_headers":
                    self._headers_out()
                for _ in range(3000):  # liveness ceiling, never asserted on
                    if _client_left(self):
                        seen.client_left.set()
                        return
                    time.sleep(0.01)
                seen.ceiling_hit = True

    return Handler


@contextlib.contextmanager
def _local_server(mode: str) -> Iterator[tuple[int, _Seen]]:
    seen = _Seen()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(mode, seen))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


_NODE_HARNESS = r"""
const http = require("http");
const fixture = JSON.parse(process.env.FIXTURE);
const vars = {};
const state = { skipped: false, lastStream: null };
const bru = {
  getEnvVar: (k) => fixture.env[k],
  // Bruno 3.x: true under the default (quickjs) safe sandbox, false under developer
  isSafeMode: () => fixture.safe === true,
  setVar: (k, v) => { vars[k] = v; },
  runner: { skipRequest: () => { state.skipped = true; } },
  // like axios: resolves with {status, data: live IncomingMessage}; rejects on
  // a non-2xx status or a header-phase timeout, with an error carrying the
  // request headers (as axios does), so a script that prints it leaks the token.
  sendRequest: (cfg) => new Promise((resolve, reject) => {
    const u = new URL(cfg.url);
    const req = http.request({ host: u.hostname, port: u.port, path: u.pathname,
        method: cfg.method, headers: cfg.headers }, (res) => {
      if (res.statusCode < 200 || res.statusCode >= 300) {
        res.destroy();
        const err = new Error("Request failed with status code " + res.statusCode);
        err.response = { status: res.statusCode };
        err.config = { headers: cfg.headers };
        reject(err);
        return;
      }
      state.lastStream = res;
      resolve({ status: res.statusCode, data: res });
    });
    req.setTimeout(cfg.timeout, () => {
      const err = new Error("timeout of " + cfg.timeout + "ms exceeded");
      err.code = "ECONNABORTED";
      err.config = { headers: cfg.headers };
      req.destroy();
      reject(err);
    });
    req.on("error", () => {});
    req.end(cfg.data);
  }),
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
(async () => {
  let threw = null;
  try { await new AsyncFunction("bru", process.env.SCRIPT)(bru); }
  catch (e) { threw = e.message; }
  console.log(JSON.stringify({
    threw, vars, skipped: state.skipped,
    destroyed: state.lastStream ? state.lastStream.destroyed : null,
  }));
  process.exit(0);
})();
"""


@dataclass
class _Run:
    threw: str | None
    vars: dict[str, str]
    skipped: bool
    destroyed: bool | None
    raw_output: str


def _run_script_under_node(
    script: str,
    port: int,
    *,
    max_wait_ms: int,
    session_id: str = "",
    safe_sandbox: bool = False,
) -> _Run:
    node = shutil.which("node")
    assert node is not None, "node is required to execute the Bruno script JS"
    assert script.strip(), "control: an empty script would make every test vacuous"
    env = {
        "baseUrl": f"http://127.0.0.1:{port}",
        "accessToken": FAKE_TOKEN,
        "disconnectPrompt": 'a prompt with "quotes" in it',
        "disconnectSessionId": session_id,
        "disconnectFirstContentMs": str(max_wait_ms),
    }
    proc = subprocess.run(  # noqa: S603
        [node, "-e", _NODE_HARNESS],
        env={
            **os.environ,
            "FIXTURE": json.dumps({"env": env, "safe": safe_sandbox}),
            "SCRIPT": script,
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    return _Run(
        threw=out["threw"],
        vars=out["vars"],
        skipped=out["skipped"],
        destroyed=out["destroyed"],
        raw_output=proc.stdout + proc.stderr,
    )


def _script() -> str:
    return _block(DISCONNECT.read_text(), "script:pre-request")


def test_a_continuously_streaming_server_is_cut_after_content_by_the_client() -> None:
    with _local_server("stream") as (port, seen):
        run = _run_script_under_node(_script(), port, max_wait_ms=60000)
        assert seen.client_left.wait(timeout=WAIT_S), (
            "the server never saw the client leave"
        )
    assert run.threw is None, run.threw
    assert run.vars["disconnectCutKind"] == "cut_after_content"
    assert int(run.vars["disconnectCutFrames"]) >= 2  # role frame + a content frame
    assert int(run.vars["disconnectCutBytes"]) > 0
    assert run.destroyed is True  # the client destroyed the socket itself
    assert run.skipped is True  # no second turn is sent by the request's own step
    assert not seen.ceiling_hit  # the cut, not the server's ceiling, ended the stream
    assert 1 <= seen.frames_sent < FRAME_CEILING
    # the turn carries the session id the audit read-back filters on
    sid = run.vars["disconnectSessionId"]
    assert sid.startswith("bru-disconnect-")
    assert seen.headers["x-session-id"] == sid
    assert seen.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert FAKE_TOKEN not in run.raw_output  # nothing prints the token


def test_a_given_session_id_is_used_and_stashed() -> None:
    with _local_server("stream") as (port, seen):
        run = _run_script_under_node(
            _script(), port, max_wait_ms=60000, session_id="given-session-1"
        )
        assert seen.client_left.wait(timeout=WAIT_S)
    assert run.vars["disconnectSessionId"] == "given-session-1"
    assert seen.headers["x-session-id"] == "given-session-1"


def test_a_server_silent_after_the_headers_fails_the_step_and_the_client_leaves() -> (
    None
):
    with _local_server("silent_after_headers") as (port, seen):
        run = _run_script_under_node(_script(), port, max_wait_ms=300)
        assert seen.client_left.wait(timeout=WAIT_S), "the client never closed"
    assert run.threw is not None
    # Two timers can end this wait: the script's own (no_content_in_time) and the
    # transport's idle timeout, which the stub arms at the same length (stream_error;
    # real bru 3.3.0 reports stream_error here). Which fires first is not defined, so
    # the contract is "fails loudly as one of exactly these two kinds, nothing cut".
    assert re.search(
        r"\((?:no_content_in_time|stream_error) after 0 bytes, 0 frames;", run.threw
    ), run.threw
    assert run.skipped is False  # a failed cut is never reported as a skipped pass
    assert run.destroyed is True
    assert FAKE_TOKEN not in run.raw_output


def test_a_server_that_never_answers_fails_the_step_without_the_token() -> None:
    with _local_server("never_answers") as (port, seen):
        run = _run_script_under_node(_script(), port, max_wait_ms=300)
        assert seen.client_left.wait(timeout=WAIT_S), "the client never closed"
    assert run.threw is not None
    assert "stream request failed" in run.threw
    assert run.skipped is False
    assert FAKE_TOKEN not in run.raw_output


def test_a_stream_that_ends_without_content_fails_the_step() -> None:
    with _local_server("no_content") as (port, _seen):
        run = _run_script_under_node(_script(), port, max_wait_ms=60000)
    assert run.threw is not None
    assert "stream_ended_before_content" in run.threw
    assert run.skipped is False


def test_a_401_fails_the_step_and_the_error_never_carries_the_token() -> None:
    with _local_server("unauthorized") as (port, _seen):
        run = _run_script_under_node(_script(), port, max_wait_ms=60000)
    assert run.threw is not None
    assert "status 401" in run.threw
    assert run.skipped is False
    assert FAKE_TOKEN not in run.raw_output
    assert FAKE_TOKEN not in run.threw


def test_the_script_fails_loudly_when_no_live_stream_is_available() -> None:
    """Safe-sandbox shape: ``sendRequest`` resolves with a plain object, not a stream."""
    original = _script()
    script = original.replace(
        "resp = await bru.sendRequest({",
        "resp = await (async () => ({ status: 200, data: {} }))({",
    )
    assert script != original, "control: the substitution must have applied"
    with _local_server("stream") as (port, _seen):
        run = _run_script_under_node(script, port, max_wait_ms=60000)
    assert run.threw is not None
    assert "--sandbox=developer" in run.threw
    assert run.skipped is False


def test_the_safe_sandbox_fails_before_anything_is_sent() -> None:
    """A3: under the default safe sandbox no chat turn (no audit row) may be started."""
    with _local_server("stream") as (port, seen):
        run = _run_script_under_node(
            _script(), port, max_wait_ms=60000, safe_sandbox=True
        )
    assert run.threw is not None
    assert "--sandbox=developer" in run.threw
    assert "nothing was sent" in run.threw
    assert run.skipped is False
    assert seen.headers == {}, "the server saw a request: the turn was sent"
    assert seen.frames_sent == 0
    assert FAKE_TOKEN not in run.raw_output


# chat/24 under node: the precondition must FAIL when the session-id var is undefined (r1 A2).
_TESTS_HARNESS = r"""
const results = [];
const test = (name, fn) => {
  try { fn(); results.push([name, "pass"]); }
  catch (e) { results.push([name, "fail: " + e.message]); }
};
const expect = (actual) => {
  const chain = {
    a: (type) => {
      if (typeof actual !== type) throw new Error("expected " + typeof actual + " to be a " + type);
      return chain;
    },
  };
  chain.to = chain; chain.be = chain; chain.and = chain; chain.not = chain;
  Object.defineProperty(chain, "empty", { get: () => {
    if (actual === "" || actual == null) throw new Error("expected not empty");
    return chain;
  }});
  return chain;
};
const fixture = JSON.parse(process.env.FIXTURE);
const bru = { getVar: () => undefined, getEnvVar: () => fixture.sessionId };
const res = {};
%s
console.log(JSON.stringify(results));
"""


def _readback_precondition(session_id: str | None) -> str:
    node = shutil.which("node")
    assert node is not None, "node is required to execute the Bruno test JS"
    body = _block(READBACK.read_text(), "tests")
    assert body.strip()
    proc = subprocess.run(  # noqa: S603
        [node, "-e", _TESTS_HARNESS % body],
        env={**os.environ, "FIXTURE": json.dumps({"sessionId": session_id})},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    results = dict(json.loads(proc.stdout.strip().splitlines()[-1]))
    key = next(k for k in results if k.startswith("precondition"))
    return str(results[key])


def test_readback_precondition_fails_when_the_session_id_is_undefined_or_empty() -> (
    None
):
    assert _readback_precondition("a-real-session") == "pass"
    assert _readback_precondition(None).startswith(
        "fail:"
    )  # String(undefined) was truthy
    assert _readback_precondition("").startswith("fail:")
