"""A fake ``docker`` on PATH that still satisfies the hermetic cluster-tool guard.

In a CI-shaped run (``scripts/ci/run-tests.sh``) every spawn must carry the shim
directory FIRST on ``PATH`` (``tests/conftest.py`` env check, SPEC 2026-10-11). The shim
holds ``kubectl`` and ``helm`` only, so a fake ``docker`` in the NEXT directory is what a
spawn resolves. Prefixed with ``_`` so pytest never collects it.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from tests._hermetic_env import hermetic_env


def write_shim(bin_dir: Path, script: str) -> Path:
    """Write an executable ``docker`` into ``bin_dir`` and return its path."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "docker"
    shim.write_text(script)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    return shim


def hermetic_path(*dirs: Path, inherit: bool = True) -> str:
    """``PATH`` with the guard's shim dir first (when the run has one), then ``dirs``,
    then the inherited entries (unless ``inherit`` is false: no real ``docker``)."""
    shim = os.environ.get("HERMETIC_SHIM_DIR")
    rest = (
        [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != shim]
        if inherit
        else []
    )
    return os.pathsep.join([*([shim] if shim else []), *map(str, dirs), *rest])


def child_env(base: dict[str, str], **overrides: str) -> dict[str, str]:
    """``base`` made hermetic (sentinel ``KUBECONFIG``, no ``KUBERNETES_SERVICE_*``),
    then ``overrides`` (use ``PATH=hermetic_path(...)`` to put a fake docker in)."""
    return hermetic_env(base, **overrides)
