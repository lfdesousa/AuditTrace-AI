"""Non-``/tmp`` evidence-dir helper for the neuter harness's own tests.

SPEC v3 §7 refuses ``/tmp`` (and ``tempfile.gettempdir()``) as an evidence
dir -- correctly: results must be durable, not routinely reaped. pytest's
own ``tmp_path`` fixture is ALWAYS rooted under ``tempfile.gettempdir()``,
so any test that needs a REAL (non-refused) evidence dir maps its
``tmp_path`` to a parallel directory under this repo's own gitignored
scratch space instead -- everything else (throwaway git repos, spec files,
fixture copies) stays under ``tmp_path`` exactly as before; only the
evidence dir itself needs to be outside ``/tmp``.

Prefixed with ``_`` so pytest never collects it as a test module.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / ".neuter_test_evidence"


def evidence_dir_for(tmp_path: Path, name: str = "ev", *, create: bool = True) -> Path:
    """A real (non-``/tmp``) evidence dir unique to this ``tmp_path`` +
    ``name``. pytest's ``tmp_path`` is collision-free WITHIN one process, but
    its name (30 chars of the test name + a per-process counter) repeats across
    pytest-xdist workers, so the worker id is part of the path.

    ``create=False`` returns the path WITHOUT making it -- needed by the
    proofs that assert a fail-closed path never created an evidence dir at
    all (creating the parent ``ROOT`` as a side effect of merely computing
    the path would silently defeat that assertion)."""
    d = ROOT / os.environ.get("PYTEST_XDIST_WORKER", "main") / tmp_path.name / name
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


_OWNER = ROOT / ".owner-pid"


def _owner_is_alive() -> bool:
    """True when another LIVE process has claimed the root (its pid is in ``_OWNER``)."""
    try:
        pid = int(_OWNER.read_text().strip())
    except (OSError, ValueError):
        return False
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)  # signal 0: existence check only, nothing is delivered
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    return True


def cleanup_root() -> None:
    """Wipe last run's evidence and claim the root, unless a live process owns it.

    A pytest session a test starts from the repo root (a child) also runs the repo's
    conftest without ``workerinput``; it must not delete the evidence the owning
    session's xdist workers are using right now. The owner is the outermost session
    (it finds no live owner, wipes, and writes its pid); a child finds that live pid
    and leaves the root alone."""
    if _owner_is_alive():
        return
    shutil.rmtree(ROOT, ignore_errors=True)
    ROOT.mkdir(parents=True, exist_ok=True)
    _OWNER.write_text(str(os.getpid()))
