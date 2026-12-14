"""Throwaway real-Redis scaffolding for the tool-result cache tests.

Prefixed with ``_`` so pytest never collects it. Mirrors
``tests/_pg_ephemeral.py`` (``free_port``, ``run_label_args``): the container
carries the run-tests label so ``scripts/ci/run-tests.sh`` can reap it, has an
explicit ``--name``, and is removed with ``docker rm -fv`` when the context
manager exits. ``atexit`` is a backstop only.

Docker being unavailable is an error, never a skip (zero-skip policy).
"""

from __future__ import annotations

import atexit
import contextlib
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from tests._pg_ephemeral import free_port, owner_label_args, run_label_args

#: The chart's rendered Redis image (one constant; same on every chart cell).
REDIS_TEST_IMAGE = "docker.io/bitnamilegacy/redis:7.2.5-debian-12-r4"


def _remove(name: str) -> None:
    subprocess.run(["docker", "rm", "-fv", name], capture_output=True, check=False)


@contextlib.contextmanager
def ephemeral_redis(name_prefix: str) -> Iterator[str]:
    """Run a throwaway Redis and yield its ``redis://`` URL.

    Raises ``RuntimeError`` when Docker or the container is unavailable.
    """
    port = free_port()
    name = f"{name_prefix}{os.getpid()}"
    atexit.register(_remove, name)
    try:
        run = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                name,
                *run_label_args(),
                *owner_label_args(),
                "-e",
                "ALLOW_EMPTY_PASSWORD=yes",
                "-p",
                f"127.0.0.1:{port}:6379",
                REDIS_TEST_IMAGE,
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if run.returncode != 0:
            raise RuntimeError(f"docker run failed: {run.stderr.strip()}")
        deadline = time.monotonic() + 60
        while True:
            ping = subprocess.run(
                ["docker", "exec", name, "redis-cli", "ping"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if ping.stdout.strip() == "PONG":
                break
            if time.monotonic() > deadline:
                raise RuntimeError("ephemeral redis did not answer PONG within 60 s")
            time.sleep(0.25)
        yield f"redis://127.0.0.1:{port}/0"
    finally:
        _remove(name)


@contextlib.contextmanager
def ephemeral_redis_acl(
    name_prefix: str, acl_text: str, ready_user: str, ready_pass: str
) -> Iterator[str]:
    """Run a throwaway, network-less Redis whose ACL is ``acl_text`` and yield its name.

    The ACL file is written to a private temp dir and bind-mounted read-only; the
    container runs as the caller's uid so it can read it. ``--network none``: the
    tests drive it through ``docker exec redis-cli`` only. Raises ``RuntimeError``
    when Docker or the container is unavailable (never a skip).
    """
    name = f"{name_prefix}{os.getpid()}"
    atexit.register(_remove, name)
    with tempfile.TemporaryDirectory(prefix="redis-acl-") as tmp:
        Path(tmp).chmod(0o755)
        acl = Path(tmp) / "users.acl"
        acl.write_text(acl_text)
        acl.chmod(0o644)
        try:
            run = subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    name,
                    *run_label_args(),
                    *owner_label_args(),
                    "--network",
                    "none",
                    "--user",
                    str(os.getuid()),
                    "-v",
                    f"{tmp}:/acl:ro",
                    "--entrypoint",
                    "/opt/bitnami/redis/bin/redis-server",
                    REDIS_TEST_IMAGE,
                    "--aclfile",
                    "/acl/users.acl",
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                    "--dir",
                    "/tmp",
                ],
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            if run.returncode != 0:
                raise RuntimeError(f"docker run failed: {run.stderr.strip()}")
            deadline = time.monotonic() + 60
            while True:
                ping = subprocess.run(
                    [
                        "docker",
                        "exec",
                        name,
                        "redis-cli",
                        "--user",
                        ready_user,
                        "--pass",
                        ready_pass,
                        "--no-auth-warning",
                        "ping",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if ping.stdout.strip() == "PONG":
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        "ephemeral ACL redis did not answer PONG within 60 s: "
                        f"{ping.stdout.strip()} {ping.stderr.strip()}"
                    )
                time.sleep(0.25)
            yield name
        finally:
            _remove(name)
