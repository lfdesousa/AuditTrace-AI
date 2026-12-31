"""A throwaway S3 store (RustFS, pinned by digest) for the real-store intake tests.

The image and the digest are the ones the ``audittrace-object-storage`` CI uses. There is
no skip: a store that cannot be started is a failure (zero-skip policy). The container has
an anonymous volume, so it is removed with its volume.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import subprocess
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass

from tests._pg_ephemeral import (
    free_port,
    owner_label_args,
    remove_ephemeral_container,
    run_label_args,
)

STORE_IMAGE = (
    "rustfs/rustfs:1.0.6@sha256:"
    "ee717072290bec9b11abfc0365f8310b00df1cd9b3639943edae47bdef05044a"
)


@dataclass(frozen=True)
class Store:
    endpoint: str
    access_key: str
    secret_key: str


def _ready(url: str) -> bool:
    with contextlib.suppress(OSError):
        with urllib.request.urlopen(url, timeout=2) as answer:  # noqa: S310
            return int(answer.status) == 200
    return False


@contextlib.contextmanager
def ephemeral_store(name_prefix: str) -> Iterator[Store]:
    """A store whose life is the ``with`` block; credentials are made for this run."""
    port = free_port()
    name = f"{name_prefix}{os.getpid()}"
    store = Store(f"127.0.0.1:{port}", secrets.token_hex(10), secrets.token_hex(20))
    command = ["docker", "run", "-d", "--rm", "--name", name]
    command += [*run_label_args(), *owner_label_args()]
    command += ["-e", f"RUSTFS_ACCESS_KEY={store.access_key}"]
    command += ["-e", f"RUSTFS_SECRET_KEY={store.secret_key}"]
    command += ["-p", f"127.0.0.1:{port}:9000", STORE_IMAGE]
    with contextlib.ExitStack() as leaving:
        leaving.callback(remove_ephemeral_container, name)
        started = subprocess.run(command, capture_output=True, text=True, timeout=300)
        if started.returncode != 0:
            raise RuntimeError(f"the store container did not start: {started.stderr}")
        deadline = time.monotonic() + 120
        while not _ready(f"http://{store.endpoint}/health/ready"):
            if time.monotonic() > deadline:
                raise RuntimeError("the store container did not become ready")
            time.sleep(0.5)
        yield store
