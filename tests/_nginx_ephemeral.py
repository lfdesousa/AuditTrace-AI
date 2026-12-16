"""Throwaway real-nginx scaffolding for the hosted curator page's live test.

Prefixed with ``_`` so pytest never collects it. Mirrors ``tests/_redis_ephemeral.py``: the
container carries the run-tests label so ``scripts/ci/run-tests.sh`` can reap it, has an
explicit ``--name``, and is removed by id with ``docker rm -fv`` when the context manager exits;
``atexit`` is a backstop only.

The container is run the way the chart runs the pod (``charts/audittrace/templates/webui/
deployment.yaml``): uid 101, read-only root, every capability dropped, no privilege escalation,
config and page mounted read-only, one tmpfs at ``/tmp`` (the chart's emptyDir). Its only network
is one published loopback port. Docker being unavailable is an error, never a skip (zero-skip
policy).
"""

from __future__ import annotations

import atexit
import contextlib
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path

from tests._pg_ephemeral import free_port, owner_label_args, run_label_args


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
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return Reply(
            resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        )
    finally:
        conn.close()


@contextlib.contextmanager
def ephemeral_nginx(
    image: str, conf: str, page: bytes, container_port: int, name_prefix: str
) -> Iterator[int]:
    """Run ``image`` on ``conf`` + ``page`` and yield the loopback port once /healthz answers.

    Raises ``RuntimeError`` when Docker or the container is unavailable or never becomes ready.
    """
    port = free_port()
    name = f"{name_prefix}{os.getpid()}"
    container_id = ""
    with tempfile.TemporaryDirectory(prefix="nginx-live-") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        html = root / "html"
        html.mkdir(mode=0o755)
        (html / "index.html").write_bytes(page)
        (html / "index.html").chmod(0o644)
        conf_file = root / "default.conf"
        conf_file.write_text(conf)
        conf_file.chmod(0o644)
        try:
            run = subprocess.run(
                [
                    "docker", "run", "-d", "--name", name,
                    *run_label_args(), *owner_label_args(),
                    "--user", "101",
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
            container_id = run.stdout.strip()
            atexit.register(_remove, container_id)
            deadline = time.monotonic() + 60
            while True:
                try:
                    if get(port, "/healthz").status == 200:
                        break
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    logs = subprocess.run(
                        ["docker", "logs", container_id],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    raise RuntimeError(
                        f"nginx did not answer /healthz within 60 s: {logs.stdout} {logs.stderr}"
                    )
                time.sleep(0.25)
            yield port
        finally:
            if container_id:
                _remove(container_id)
