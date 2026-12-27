"""Run one ``script:pre-request`` or ``tests`` block of a Bruno request under node.

Bruno's globals are stubbed (``bru``, ``req``, ``res``, ``test``, and the few ``expect`` forms the
measurement requests use: ``to.equal``, ``to.match``, ``to.deep.equal``). node is a hard requirement
(zero-skip policy): its absence FAILS the tests.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from tests._bruno_blocks import _block

_HARNESS = r"""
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


def run_block(
    path: Path, block: str, fixture: dict[str, Any], *, check: bool = True
) -> dict[str, Any]:
    """Execute ``block`` of ``path``; with ``check=False`` a thrown error is returned."""
    node = shutil.which("node")
    assert node is not None, "node is required to execute the Bruno JS"
    body = _block(path.read_text(encoding="utf-8"), block)
    assert body, f"{path.name} has no {block} block"
    proc = subprocess.run(  # noqa: S603
        [node, "-e", _HARNESS % body],
        env={**os.environ, "FIXTURE": json.dumps(fixture)},
        capture_output=True,
        text=True,
        timeout=60,
        check=check,
    )
    if proc.returncode != 0:
        return {"error": proc.stderr}
    out: dict[str, Any] = json.loads(proc.stdout)
    return out


def pre_request(path: Path, env: dict[str, str]) -> dict[str, Any]:
    """The body and headers the pre-request script sends for ``env``."""
    out = run_block(
        path, "script:pre-request", {"status": 0, "body": "", "env": env, "vars": {}}
    )
    sent: dict[str, Any] = out["sent"]
    return sent


def env_vars(path: Path) -> dict[str, str]:
    """The ``vars`` block of one environment file."""
    got: dict[str, str] = {}
    for raw in _block(path.read_text(encoding="utf-8"), "vars").splitlines():
        key, sep, value = raw.strip().partition(":")
        if sep:
            got[key.strip()] = value.strip()
    return got
