"""Shared throwaway-``postgres:18.3`` scaffolding for the RLS proof suites
(SPEC v3 §8: ``tests/test_acl_ownership_rls.py``, ``test_console_store_rls_postgres.py``,
``test_rls_isolation.py``).

Prefixed with ``_`` so pytest never collects it as a test module (it has no
``test_*`` names and doesn't match ``python_files``). Container names and
DSN shapes are unchanged from what each file used to build inline; the only
behavioural change is the three non-durable flags (crash-durability only --
MVCC/RLS/rollback are unaffected, and no test restarts Postgres), so these
throwaway, single-use RLS proof containers commit faster without weakening
what they prove.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator, Mapping

from sqlalchemy import create_engine, text

from scripts.ci.pg_image import PG_TEST_IMAGE
from tests._ephemeral_owner import owner_label_args as owner_label_args
from tests._ephemeral_reaper import ReapReport as ReapReport
from tests._ephemeral_reaper import (
    reap_dead_owner_containers as reap_dead_owner_containers,
)

#: SPEC v3 §8 -- crash-durability only. Kept as one named tuple of flags so
#: every ephemeral-Postgres caller in this repo uses the identical set (the
#: deployables guard's positive control asserts this file matches its
#: regex).
NONDURABLE_FLAGS = (
    "-c",
    "fsync=off",
    "-c",
    "synchronous_commit=off",
    "-c",
    "full_page_writes=off",
)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


#: Set by scripts/ci/run-tests.sh (BL-4). The label lets the wrapper find and
#: remove this run's containers when SIGTERM skips this module's ``atexit``.
RUN_ID_ENV = "RUN_TESTS_ID"
RUN_ID_LABEL = "audittrace.run-tests-id"


def run_label_args(environ: Mapping[str, str] | None = None) -> list[str]:
    """``--label`` args binding a container to the run-tests.sh run, if any."""
    run_id = (os.environ if environ is None else environ).get(RUN_ID_ENV)
    return ["--label", f"{RUN_ID_LABEL}={run_id}"] if run_id else []


def remove_ephemeral_container(name: str) -> None:
    """Force-remove one ephemeral container AND its anonymous data volume.

    The postgres image declares a VOLUME, so ``rm -f`` alone leaves a dangling
    anonymous volume per container (3,835 of them filled the disk). ``-v`` is
    the smallest complete fix: it covers every removal path, including the
    ``--rm`` race, without changing how the container is created.
    """
    subprocess.run(["docker", "rm", "-fv", name], capture_output=True)


def start_ephemeral_postgres(name_prefix: str, password: str, db: str) -> str | None:
    """Spin a throwaway, non-durable ``postgres:18.3`` container.

    Returns the ``postgresql+psycopg2://`` DSN, or ``None`` (caller should
    skip) when Docker is unavailable. The container is ``--rm``, carries the
    owner label the session-start reaper keys on (``tests._ephemeral_reaper``),
    and is force-removed via ``atexit`` as a backstop. ``atexit`` does not run on
    SIGKILL or SIGTERM, so a killed run is cleaned by the NEXT session's reaper;
    prefer ``ephemeral_postgres`` (the container lives exactly as long as a
    ``with`` block).
    """
    if shutil.which("docker") is None:
        return None
    try:
        subprocess.run(["docker", "info"], check=True, capture_output=True, timeout=10)
    except Exception:
        return None

    port = free_port()
    name = f"{name_prefix}{os.getpid()}"
    try:
        subprocess.run(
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
                f"POSTGRES_PASSWORD={password}",
                "-e",
                f"POSTGRES_DB={db}",
                "-p",
                f"{port}:5432",
                PG_TEST_IMAGE,
                *NONDURABLE_FLAGS,
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
    except Exception:
        return None

    atexit.register(lambda: remove_ephemeral_container(name))

    dsn = f"postgresql+psycopg2://postgres:{password}@127.0.0.1:{port}/{db}"
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            engine = create_engine(dsn, future=True)
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            engine.dispose()
            return dsn
        except Exception:
            time.sleep(0.5)
    remove_ephemeral_container(name)
    return None


@contextlib.contextmanager
def ephemeral_postgres(name_prefix: str, password: str, db: str) -> Iterator[str]:
    """A throwaway ``postgres:18.3`` whose life is the ``with`` block.

    Raises ``RuntimeError`` when Docker or the container is unavailable (a
    fixture turns that into a failure: the zero-skip policy has no skip here).
    """
    dsn = start_ephemeral_postgres(name_prefix, password, db)
    if dsn is None:
        raise RuntimeError(
            "no ephemeral postgres:18.3 could be started (Docker unavailable?)"
        )
    try:
        yield dsn
    finally:
        remove_ephemeral_container(f"{name_prefix}{os.getpid()}")
