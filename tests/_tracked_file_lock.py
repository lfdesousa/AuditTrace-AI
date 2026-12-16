"""Session-long read-only lock on the ACL WU-2c-A0 tracked files.

Extracted from ``tests/conftest.py`` (2026-12-16) so the record/restore runs
EXACTLY ONCE per pytest session, on the controller (or the serial process),
and never in a pytest-xdist worker. The old per-worker session fixture let a
late worker record the read-only mode (555/444) another worker had already set
as "the original", so every parallel full run left both files read-only.

Fail-closed by construction: NOTHING in the environment can switch the lock
off. The two ways a session skips it, each logged with its reason:

* it is an xdist worker (the controller owns the lock);
* it is a pytest nested inside the owning session: the owner writes its pid to
  an owner file, and the file only counts while that pid is a LIVE ANCESTOR of
  the current process. A stale, dead or forged pid that is not an ancestor is
  ignored and the session locks.

Residue of a killed run (no write bits) is not adopted as "the original": it is
rebuilt from the executable bit (the only mode bit git tracks) and the umask.
The test-only root seam is a pytest option of ``_tracked_file_lock_plugin``,
never an environment variable. Each guard has a test that fails without it
(``tests/test_tracked_file_lock.py``).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import stat
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
_DEFAULT_UMASK = 0o022


def tracked_files(root: Path | None = None) -> tuple[Path, ...]:
    base = root or Path(__file__).resolve().parent.parent
    return (
        base / "scripts" / "setup-memory-scopes.sh",
        base
        / "charts"
        / "audittrace"
        / "templates"
        / "keycloak"
        / "configmap-memory-scopes-script.yaml",
    )


def _umask() -> int:
    """The process umask, read without changing it (no umask(0) window)."""
    try:
        text = Path("/proc/self/status").read_text()
    except OSError:
        return _DEFAULT_UMASK
    match = re.search(r"^Umask:\s*([0-7]+)", text, re.MULTILINE)
    return int(match.group(1), 8) if match else _DEFAULT_UMASK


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
    """Strip write bits from each existing path; return the modes to restore.

    If any step fails, everything already locked is restored before the error
    propagates (``ExitStack`` callback, dropped with ``pop_all`` on success).
    """
    assert os.geteuid() != 0, (
        "refusing to run the test session as root: chmod-based "
        "tracked-file write protection (ACL WU-2c-A0) is a no-op for "
        "root, which ignores file permission bits entirely"
    )
    recorded: dict[Path, int] = {}
    with contextlib.ExitStack() as stack:
        stack.callback(restore, recorded)
        for path in paths:
            if not path.exists():
                continue
            observed = stat.S_IMODE(path.stat().st_mode)
            recorded[path] = original_mode(observed)
            path.chmod(observed & ~_WRITE_BITS)
        stack.pop_all()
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


# ── owner file: who holds the lock, honoured only for a live ancestor ────────


def owner_file(paths: tuple[Path, ...]) -> Path:
    key = hashlib.sha256(str(paths[0].resolve()).encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"tracked-file-lock-{key}.owner"


def write_owner(paths: tuple[Path, ...]) -> None:
    owner_file(paths).write_text(str(os.getpid()))


def release_owner(paths: tuple[Path, ...]) -> None:
    with contextlib.suppress(OSError):
        owner_file(paths).unlink()


def _parent_of(pid: int) -> int:
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return 0
    # "pid (comm) state ppid ...": comm may contain spaces and parentheses.
    return int(stat_line.rsplit(")", 1)[1].split()[1])


def _is_live_ancestor(pid: int) -> bool:
    current = os.getpid()
    for _ in range(64):  # a process tree is never this deep; bounds a /proc cycle
        current = _parent_of(current)
        if current <= 1:
            return False
        if current == pid:
            return True
    return False


def live_ancestor_owner(paths: tuple[Path, ...]) -> int | None:
    """The owner pid from the owner file, only if it is a live ancestor of us."""
    try:
        pid = int(owner_file(paths).read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if _is_live_ancestor(pid) else None
