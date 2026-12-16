"""Throwaway real-nginx scaffolding for the hosted curator page's live test.

Prefixed with ``_`` so pytest never collects it. Mirrors ``tests/_redis_ephemeral.py``: the
container carries the run-tests label so ``scripts/ci/run-tests.sh`` can reap it, has an
explicit ``--name`` chosen BEFORE ``docker run``, and removal by that name (``docker rm -fv``) is
registered before the run (an ``ExitStack`` callback, plus ``atexit`` as a backstop), so a failed
``docker run``, a Ctrl-C during it, a readiness timeout or a failing test body all leave nothing.

The container is run the way the chart runs the pod (``charts/audittrace/templates/webui/
deployment.yaml``): uid 101, read-only root, every capability dropped, no privilege escalation,
config and page mounted read-only, one tmpfs at ``/tmp`` (the chart's emptyDir). Its only network
is one published loopback port. Docker being unavailable is an error, never a skip (zero-skip
policy).
"""

from __future__ import annotations

import atexit
import contextlib
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path

from tests._pg_ephemeral import free_port, owner_label_args, run_label_args

#: The uid the container runs as; the live test asserts the rendered pod uses the same one.
RUN_AS_USER = "101"


@dataclass(frozen=True)
class Reply:
    """One HTTP answer: status, lower-cased header map, raw body."""

    status: int
    headers: dict[str, str]
    body: bytes


def _remove(container_id: str) -> None:
    subprocess.run(
        ["docker", "rm", "-fv", container_id], capture_output=True, check=False
    )


def get(port: int, path: str) -> Reply:
    """GET ``path`` from the loopback port, never following a redirect."""
    with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        conn.request("GET", path)
        resp = conn.getresponse()
        return Reply(
            resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        )


def _wait_ready(name: str, port: int) -> None:
    """Block until /healthz answers 200, or raise ``RuntimeError`` with the container's logs."""
    deadline = time.monotonic() + 60
    while True:
        with contextlib.suppress(OSError):
            if get(port, "/healthz").status == 200:
                return
        if time.monotonic() > deadline:
            logs = subprocess.run(
                ["docker", "logs", name], capture_output=True, text=True, check=False
            )
            raise RuntimeError(
                f"nginx did not answer /healthz within 60 s: {logs.stdout} {logs.stderr}"
            )
        time.sleep(0.25)


@contextlib.contextmanager
def ephemeral_nginx(
    image: str, conf: str, page: bytes, container_port: int, name_prefix: str
) -> Iterator[int]:
    """Run ``image`` on ``conf`` + ``page`` and yield the loopback port once /healthz answers.

    Raises ``RuntimeError`` when Docker or the container is unavailable or never becomes ready.
    The container name is chosen, and its removal registered, before ``docker run`` starts.
    """
    port = free_port()
    name = f"{name_prefix}{uuid.uuid4().hex[:12]}"
    with contextlib.ExitStack() as stack:
        tmp = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="nginx-live-"))
        )
        tmp.chmod(0o755)
        html = tmp / "html"
        html.mkdir(mode=0o755)
        (html / "index.html").write_bytes(page)
        (html / "index.html").chmod(0o644)
        conf_file = tmp / "default.conf"
        conf_file.write_text(conf)
        conf_file.chmod(0o644)
        # Registered BEFORE the run (callbacks run last-in-first-out: the container goes first,
        # then the temp dir): a failed run, a Ctrl-C during it or a failing body all remove it.
        atexit.register(_remove, name)
        stack.callback(_remove, name)
        run = subprocess.run(
            [
                "docker", "run", "-d", "--name", name,
                *run_label_args(), *owner_label_args(),
                "--user", RUN_AS_USER,
                "--read-only",
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--tmpfs", "/tmp",  # noqa: S108 - the chart's emptyDir at /tmp
                "-v", f"{html}:/usr/share/nginx/html:ro",
                "-v", f"{conf_file}:/etc/nginx/conf.d/default.conf:ro",
                "-p", f"127.0.0.1:{port}:{container_port}",
                image,
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )  # fmt: skip
        if run.returncode != 0:
            raise RuntimeError(f"docker run failed: {run.stderr.strip()}")
        _wait_ready(name, port)
        yield port
