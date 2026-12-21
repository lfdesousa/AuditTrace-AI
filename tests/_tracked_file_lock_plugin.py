"""Plugin loaded (``-p``) only by tests/test_tracked_file_lock.py's sessions.

Two jobs, both test-only:

* registers ``--tracked-file-lock-root``, the seam that points the lock at a
  COPY of the two tracked files. It is an option of this plugin and not an
  environment variable on purpose: a normal top-level run never loads the
  plugin, so nothing exported in a shell or a CI step can redirect the lock
  away from the real files.
* forces the xdist interleaving that broke the old per-worker fixture: gw0
  locks and holds the files, gw1 starts its session 2 s later (it would record
  the LOCKED mode as "the original") and is the last worker out (8 s), after
  gw0 restored (4 s). With one record/restore per session none of this can
  matter. Harmless in a serial run (no PYTEST_XDIST_WORKER).
"""

import os
import time

import pytest

_waited = False


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--tracked-file-lock-root",
        dest="tracked_file_lock_root",
        default=None,
        help="test-only: lock a copy of the tracked files under this root",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    global _waited
    if not _waited and os.environ.get("PYTEST_XDIST_WORKER") == "gw1":
        _waited = True
        time.sleep(2)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> None:
    """A worker's session fixtures are torn down with its LAST test (nextitem
    is None), so that is where gw0 / gw1 are held back."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if nextitem is None and worker in ("gw0", "gw1"):
        time.sleep(4 if worker == "gw0" else 8)
