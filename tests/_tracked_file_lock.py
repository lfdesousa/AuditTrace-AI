"""Session-long read-only lock on the ACL WU-2c-A0 tracked files.

Extracted from ``tests/conftest.py`` (2026-12-16) so the record/restore runs
EXACTLY ONCE per pytest session, on the controller (or the serial process),
and never in a pytest-xdist worker. The old per-worker session fixture let a
late worker record the read-only mode (555/444) another worker had already set
as "the original", so every parallel full run left both files read-only.

Guards, each with the test that fails when it is removed
(``tests/test_tracked_file_lock.py``):

* controller-only: the caller (``conftest.pytest_configure``) skips workers;
* nested sessions: ``OWNER_ENV`` is exported by the owning session, a nested
  pytest started by a test sees it and leaves the files alone;
* stale residue: a SIGKILLed run leaves the files read-only; the next session
  does not adopt that as "the original" but rebuilds it from the executable
  bit (the only mode bit git tracks) and the umask.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

#: Deliberately NOT prefixed AUDITTRACE_: tests/conftest.py clears every
#: AUDITTRACE_* variable at import, which would erase these.
#: Exported by the session that owns the lock; inherited by workers and by any
#: nested pytest a test starts, which must then leave the files alone.
OWNER_ENV = "TRACKED_FILE_LOCK_OWNER"
#: Test seam: lock a copy of the two files under this root instead of the repo.
ROOT_ENV = "TRACKED_FILE_LOCK_ROOT"

_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def tracked_files() -> tuple[Path, ...]:
    root = Path(os.environ.get(ROOT_ENV) or Path(__file__).resolve().parent.parent)
    return (
        root / "scripts" / "setup-memory-scopes.sh",
        root
        / "charts"
        / "audittrace"
        / "templates"
        / "keycloak"
        / "configmap-memory-scopes-script.yaml",
    )


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def original_mode(observed: int) -> int:
    """The mode to restore for a file observed at ``observed``.

    A mode with any write bit is the real original. A mode with none is
    residue of a killed run: rebuild it from the executable bit and the umask
    (git tracks only 100755 vs 100644; a fresh checkout gets 777/666 & ~umask).
    """
    if observed & _WRITE_BITS:
        return observed
    base = 0o777 if observed & 0o111 else 0o666
    return base & ~_umask()


def lock(paths: tuple[Path, ...]) -> dict[Path, int]:
    """Strip write bits from each existing path; return the modes to restore."""
    assert os.geteuid() != 0, (
        "refusing to run the test session as root: chmod-based "
        "tracked-file write protection (ACL WU-2c-A0) is a no-op for "
        "root, which ignores file permission bits entirely"
    )
    recorded: dict[Path, int] = {}
    try:
        for path in paths:
            if not path.exists():
                continue
            observed = stat.S_IMODE(path.stat().st_mode)
            recorded[path] = original_mode(observed)
            path.chmod(observed & ~_WRITE_BITS)
    except BaseException:
        restore(recorded)
        raise
    return recorded


def restore(recorded: dict[Path, int]) -> None:
    """Restore every recorded mode; collect failures and raise them together."""
    errors: list[str] = []
    for path, mode in recorded.items():
        try:
            path.chmod(mode)
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    if errors:
        raise RuntimeError(
            "ACL WU-2c-A0 tracked-file mode restoration failed for: "
            + "; ".join(errors)
        )
