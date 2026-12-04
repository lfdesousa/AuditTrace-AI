"""``curl_cfg_quote`` round-trips a secret through ``curl -K <(...)`` byte-exact.

Four scripts hand a secret to curl as a CONFIG on a file descriptor (so the argv
carries only ``/dev/fd/N``). The config value is double-quoted, so the quoting
function must escape exactly what curl decodes. Each copy of the function is
extracted from its script and run in bash against the real ``curl`` and a local
HTTP server; the server's decoded form field must equal the secret.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from tests._hermetic_env import hermetic_env

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
OWNERS = [
    "post-deploy-verify.sh",
    "mint-dev-jwt.sh",
    "setup-human-user.sh",
    "audittrace-login",
]

SECRETS = [
    "plain-0123456789",
    'with"double"quote',
    "back\\slash\\\\double",
    "dollar$HOME and `backtick` and 'single'",
    "tab\there",
    "new\nline\r\nend",
    "unicode-é-日本",
    '\\"tricky\\"',
]

pytestmark = pytest.mark.skipif(shutil.which("curl") is None, reason="curl needed")


def _function(owner: str) -> str:
    text = (SCRIPTS / owner).read_text(encoding="utf-8")
    match = re.search(r"^curl_cfg_quote\(\) \{\n.*?^\}\n", text, re.M | re.S)
    assert match, f"{owner} has no curl_cfg_quote"
    return match.group(0)


class _Capture(BaseHTTPRequestHandler):
    bodies: list[str] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0"))
        _Capture.bodies.append(self.rfile.read(length).decode())
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture()
def server():
    _Capture.bodies = []
    httpd = HTTPServer(("127.0.0.1", 0), _Capture)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=10)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("secret", SECRETS, ids=range(len(SECRETS)))
def test_the_secret_round_trips_through_a_curl_config_fd(
    owner: str, secret: str, server: int, tmp_path: Path
) -> None:
    harness = tmp_path / "h.sh"
    harness.write_text(
        _function(owner) + "curl -sS -K <(printf 'data-urlencode = \"field=%s\"\\n' "
        '"$(curl_cfg_quote "$SECRET")") "http://127.0.0.1:${PORT}/" \n'
    )
    proc = subprocess.run(
        ["bash", str(harness)],
        env=hermetic_env(SECRET=secret, PORT=str(server)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert len(_Capture.bodies) == 1
    assert parse_qs(_Capture.bodies[0], keep_blank_values=True)["field"] == [secret]


@pytest.mark.parametrize("owner", OWNERS)
def test_the_four_copies_are_identical(owner: str) -> None:
    def body(name: str) -> list[str]:  # indentation differs per script style
        return [ln.strip() for ln in _function(name).split("{", 1)[1].splitlines()]

    assert body(owner) == body(OWNERS[0])


def test_neuter_an_unescaped_double_quote_breaks_the_round_trip(
    server: int, tmp_path: Path
) -> None:
    """The escaping is load-bearing: without it a `"` ends the config string."""
    harness = tmp_path / "h.sh"
    harness.write_text(
        'curl_cfg_quote() { printf "%s" "$1"; }\n'
        "curl -sS -K <(printf 'data-urlencode = \"field=%s\"\\n' "
        '"$(curl_cfg_quote "$SECRET")") "http://127.0.0.1:${PORT}/" \n'
    )
    subprocess.run(
        ["bash", str(harness)],
        env=hermetic_env(SECRET='with"double"quote', PORT=str(server)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    bodies = _Capture.bodies
    got = parse_qs(bodies[0], keep_blank_values=True).get("field") if bodies else None
    assert got != ['with"double"quote']
