"""The ACL WU-2c-A0 tracked-file lock records and restores the true modes once
per session, serial or under pytest-xdist (fix 2026-12-16)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess  # noqa: S404 - fixed argv, real pytest session under test
import sys
from pathlib import Path

import pytest

from tests import _tracked_file_lock as _tfl

REPO = Path(__file__).resolve().parent.parent
PROBE = "tests/_tracked_file_lock_probe.py"
EXEC_MODE, DATA_MODE = 0o775, 0o664


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def tracked_root(tmp_path: Path) -> Path:
    """A copy of the two tracked files at a known, writable mode."""
    root = tmp_path / "root"
    for real in _real_files():
        copy = root / real.relative_to(REPO)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(real, copy)
    return root


def _real_files() -> tuple[Path, ...]:
    return (
        REPO / "scripts" / "setup-memory-scopes.sh",
        REPO
        / "charts/audittrace/templates/keycloak/configmap-memory-scopes-script.yaml",
    )


def _files(root: Path) -> tuple[Path, Path]:
    return tuple(root / f.relative_to(REPO) for f in _real_files())  # type: ignore[return-value]


def _set_modes(root: Path, modes: tuple[int, int]) -> None:
    for path, mode in zip(_files(root), modes, strict=True):
        path.chmod(mode)


def _session(
    root: Path, *extra: str, keep_owner: bool = False
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != _tfl.OWNER_ENV}
    if keep_owner:
        env[_tfl.OWNER_ENV] = "1"
    env[_tfl.ROOT_ENV] = str(root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests._tracked_file_lock_plugin",
            "-o",
            "addopts=",
            "-q",
            PROBE,
            *extra,
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


# ── unit: original_mode / lock / restore ─────────────────────────────────────


def test_original_mode_keeps_a_writable_mode_and_rebuilds_residue() -> None:
    mask = _umask()
    assert _tfl.original_mode(0o775) == 0o775
    assert _tfl.original_mode(0o755) == 0o755
    assert _tfl.original_mode(0o555) == 0o777 & ~mask
    assert _tfl.original_mode(0o444) == 0o666 & ~mask


def test_lock_strips_write_bits_and_restore_returns_the_exact_mode(
    tmp_path: Path,
) -> None:
    script = tmp_path / "s.sh"
    script.write_text("x")
    script.chmod(0o750)
    recorded = _tfl.lock((script, tmp_path / "missing"))
    assert _mode(script) == 0o550
    with pytest.raises(PermissionError):
        script.open("a")
    _tfl.restore(recorded)
    assert _mode(script) == 0o750


def test_lock_failure_restores_what_it_already_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    for p in (first, second):
        p.write_text("x")
        p.chmod(0o664)
    real_chmod = Path.chmod
    failed: list[Path] = []

    def flaky(self: Path, mode: int, **kw: bool) -> None:
        if self == second and not failed:  # fail the locking chmod only
            failed.append(self)
            raise OSError("boom")
        real_chmod(self, mode, **kw)

    monkeypatch.setattr(Path, "chmod", flaky)
    with pytest.raises(OSError, match="boom"):
        _tfl.lock((first, second))
    monkeypatch.undo()
    assert _mode(first) == 0o664


def test_restore_reports_every_failure_together(tmp_path: Path) -> None:
    gone_a, gone_b = tmp_path / "x" / "a", tmp_path / "x" / "b"
    with pytest.raises(RuntimeError) as err:
        _tfl.restore({gone_a: 0o644, gone_b: 0o644})
    assert str(gone_a) in str(err.value) and str(gone_b) in str(err.value)


# ── real pytest sessions ─────────────────────────────────────────────────────


@pytest.mark.parametrize("workers", ["0", "2"])
def test_session_restores_the_true_modes(tracked_root: Path, workers: str) -> None:
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    run = _session(tracked_root, "-n", workers)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "9 passed" in run.stdout, run.stdout
    assert tuple(_mode(p) for p in _files(tracked_root)) == (EXEC_MODE, DATA_MODE)


def test_session_after_a_killed_run_heals_the_residue(tracked_root: Path) -> None:
    _set_modes(tracked_root, (0o555, 0o444))
    run = _session(tracked_root, "-n", "2")
    assert run.returncode == 0, run.stdout + run.stderr
    mask = _umask()
    assert tuple(_mode(p) for p in _files(tracked_root)) == (
        0o777 & ~mask,
        0o666 & ~mask,
    )


def test_a_nested_session_leaves_the_owners_lock_alone(tracked_root: Path) -> None:
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    run = _session(tracked_root, "-n", "0", "-k", "locked", keep_owner=True)
    # The nested session took no lock (so the probe's "locked" asserts fail)
    # and restored nothing: the modes are exactly what the owner left.
    assert run.returncode != 0
    assert tuple(_mode(p) for p in _files(tracked_root)) == (EXEC_MODE, DATA_MODE)


def test_an_xdist_worker_never_locks_or_exports_the_owner_marker(
    tracked_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from tests import conftest

    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    monkeypatch.setenv(_tfl.ROOT_ENV, str(tracked_root))
    monkeypatch.delenv(_tfl.OWNER_ENV, raising=False)
    conftest._acl_wu2c_lock_tracked_files(SimpleNamespace(workerinput={}))  # type: ignore[arg-type]
    assert tuple(_mode(p) for p in _files(tracked_root)) == (EXEC_MODE, DATA_MODE)
    assert _tfl.OWNER_ENV not in os.environ
