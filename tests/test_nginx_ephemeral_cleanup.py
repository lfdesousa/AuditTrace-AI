"""Cleanup guard for ``tests/_nginx_ephemeral.py`` (#510 round 2, finding F1).

The container is named, and its removal registered, BEFORE ``docker run``. When ``docker run``
itself fails after the container was created (a published port already taken: the ``free_port``
bind-release-reuse race under xdist), the container used to be left in state Created. This test
forces exactly that and asserts no container with the name prefix survives. Ctrl-C during the run
shares the same registration; its timing is not deterministic, so it is not a test (the probe
output is in the PR body).

Docker or the image being unavailable is an error, never a skip (zero-skip policy).
"""

from __future__ import annotations

import socket
import subprocess
import uuid
from pathlib import Path

import pytest

import tests._nginx_ephemeral as ne

REPO = Path(__file__).resolve().parents[1]
BASE_PREFIX = "audittrace-test-nginx-cleanup-"
CONF = "server { listen 8080; location = /healthz { return 200 'ok'; } }"


def _image() -> str:
    text = (REPO / "charts" / "audittrace" / "values.yaml").read_text()
    (line,) = [
        ln for ln in text.splitlines() if ln.startswith('  image: "docker.io/nginxinc/')
    ]
    return line.split('"')[1]


def _own_prefix() -> str:
    """A name prefix no other test, worker, suite or older run shares: asserts see only OUR container."""
    return f"{BASE_PREFIX}{uuid.uuid4().hex[:8]}-"


def _leftovers(prefix: str) -> list[str]:
    out = subprocess.run(
        ["docker", "ps", "-a", "--filter", f"name={prefix}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


def test_failed_docker_run_leaves_no_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """A taken port makes ``docker run`` fail after create: nothing may survive."""
    prefix = _own_prefix()
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        monkeypatch.setattr(ne, "free_port", lambda: busy.getsockname()[1])
        with (
            pytest.raises(RuntimeError, match="docker run failed"),
            ne.ephemeral_nginx(_image(), CONF, b"x", 8080, prefix),
        ):
            pytest.fail("the context manager must not be entered")
    assert _leftovers(prefix) == []


def test_failing_body_leaves_no_container() -> None:
    prefix = _own_prefix()
    with (
        pytest.raises(AssertionError, match="body failed"),
        ne.ephemeral_nginx(_image(), CONF, b"x", 8080, prefix),
    ):
        raise AssertionError("body failed")
    assert _leftovers(prefix) == []
