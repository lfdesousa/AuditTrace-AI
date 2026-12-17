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
    root: Path, *extra: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(env_extra or {})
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
            "--tracked-file-lock-root",
            str(root),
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
    assert "10 passed" in run.stdout, run.stdout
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
    """This test process plays the owner: it is a live ancestor of the session."""
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    paths = _files(tracked_root)
    _tfl.write_owner(paths)
    try:
        run = _session(tracked_root, "-n", "0", "-k", "locked")
    finally:
        _tfl.owner_file(paths).unlink(missing_ok=True)
    # The nested session took no lock (so the probe's "locked" asserts fail)
    # and restored nothing: the modes are exactly what the owner left.
    assert run.returncode != 0
    assert tuple(_mode(p) for p in paths) == (EXEC_MODE, DATA_MODE)


def test_a_forged_owner_env_does_not_disable_the_lock(tracked_root: Path) -> None:
    """F1: the owner marker used to be an env var; exporting it switched the
    guard off in a normal top-level run. No environment variable may do that."""
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    forged = {"TRACKED_FILE_LOCK_OWNER": "1", "TRACKED_FILE_LOCK_ROOT": "/nonexistent"}
    run = _session(tracked_root, "-n", "2", env_extra=forged)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "10 passed" in run.stdout, run.stdout
    assert tuple(_mode(p) for p in _files(tracked_root)) == (EXEC_MODE, DATA_MODE)


def test_a_stale_owner_file_does_not_disable_the_lock(tracked_root: Path) -> None:
    """An owner file naming a live pid that is NOT an ancestor (and a dead one)
    is ignored: the session locks and restores."""
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    paths = _files(tracked_root)
    sibling = subprocess.Popen(  # noqa: S603 - fixed argv, reaped below
        [sys.executable, "-c", "import time; time.sleep(120)"]
    )
    try:
        for pid in (sibling.pid, 2**22 + 12345):
            _tfl.owner_file(paths).write_text(f"{pid} {_tfl._start_time(pid)}")
            run = _session(tracked_root, "-n", "0")
            assert run.returncode == 0, run.stdout + run.stderr
            assert tuple(_mode(p) for p in paths) == (EXEC_MODE, DATA_MODE)
    finally:
        sibling.terminate()
        sibling.wait(timeout=30)
        _tfl.owner_file(paths).unlink(missing_ok=True)


def test_the_root_comes_only_from_the_plugin_option_never_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F1: a top-level run resolves the REAL files whatever is exported."""
    from types import SimpleNamespace

    from tests import conftest

    monkeypatch.setenv("TRACKED_FILE_LOCK_ROOT", str(tmp_path))
    no_option = SimpleNamespace(getoption=lambda name, default=None: default)
    assert conftest._acl_wu2c_tracked_paths(no_option) == _real_files()  # type: ignore[arg-type]
    with_option = SimpleNamespace(
        getoption=lambda name, default=None: (
            str(tmp_path) if name == "tracked_file_lock_root" else default
        )
    )
    assert conftest._acl_wu2c_tracked_paths(with_option) == _files(tmp_path)  # type: ignore[arg-type]


def test_an_xdist_worker_never_locks_and_logs_why(
    tracked_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    from tests import conftest

    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    config = SimpleNamespace(
        workerinput={},
        getoption=lambda name, default=None: (
            str(tracked_root) if name == "tracked_file_lock_root" else default
        ),
    )
    with caplog.at_level("INFO", logger="tests._tracked_file_lock"):
        conftest._acl_wu2c_lock_tracked_files(config)  # type: ignore[arg-type]
    assert tuple(_mode(p) for p in _files(tracked_root)) == (EXEC_MODE, DATA_MODE)
    assert "xdist worker" in caplog.text
    assert not _tfl.owner_file(_files(tracked_root)).exists()


def test_a_nested_session_logs_why_it_skipped_the_lock(
    tracked_root: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from tests import conftest

    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    monkeypatch.setattr(_tfl, "live_ancestor_owner", lambda paths: 4242)
    monkeypatch.setattr(
        conftest, "_ACL_WU2C_PATHS", []
    )  # this process owns the real lock
    config = SimpleNamespace(getoption=lambda name, default=None: str(tracked_root))
    with caplog.at_level("WARNING", logger="tests._tracked_file_lock"):
        conftest._acl_wu2c_lock_tracked_files(config)  # type: ignore[arg-type]
    assert "nested session inside owner pid 4242" in caplog.text
    assert tuple(_mode(p) for p in _files(tracked_root)) == (EXEC_MODE, DATA_MODE)


def test_a_nested_pytest_in_a_real_session_does_not_unlock_it(
    tracked_root: Path,
) -> None:
    """F2, end to end and with NO forged owner file: the outer session's own
    owner file is what makes the nested pytest (started by a probe test with the
    inherited environment) skip the lock. Fails if the owning session never
    writes it, or never releases it."""
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    paths = _files(tracked_root)
    run = _session(tracked_root, "-n", "0", "-k", "nested_pytest_keeps")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "1 passed" in run.stdout, run.stdout
    assert tuple(_mode(p) for p in paths) == (EXEC_MODE, DATA_MODE)
    assert not _tfl.owner_file(paths).exists()


def test_an_owner_file_whose_pid_was_reused_is_ignored(tracked_root: Path) -> None:
    """A8: an ancestor's pid with the wrong process start time is a recycled
    pid, not the owner. The session locks and restores."""
    _set_modes(tracked_root, (EXEC_MODE, DATA_MODE))
    paths = _files(tracked_root)
    _tfl.owner_file(paths).write_text(f"{os.getpid()} 1")
    try:
        run = _session(tracked_root, "-n", "0")
    finally:
        _tfl.owner_file(paths).unlink(missing_ok=True)
    assert run.returncode == 0, run.stdout + run.stderr
    assert tuple(_mode(p) for p in paths) == (EXEC_MODE, DATA_MODE)


def test_a_reentrant_configure_in_the_owner_does_not_relock(
    tracked_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A10: calling the hook again in the process that already owns the lock
    must not re-lock and rewrite the recorded original (a 755 script would be
    restored as 775)."""
    from types import SimpleNamespace

    from tests import conftest

    _set_modes(tracked_root, (0o755, 0o644))
    paths = _files(tracked_root)
    monkeypatch.setattr(conftest, "_ACL_WU2C_LOCKED", {})
    monkeypatch.setattr(conftest, "_ACL_WU2C_PATHS", [])
    config = SimpleNamespace(
        getoption=lambda name, default=None: (
            str(tracked_root) if name == "tracked_file_lock_root" else default
        )
    )
    with caplog.at_level("INFO", logger="tests._tracked_file_lock"):
        conftest._acl_wu2c_lock_tracked_files(config)  # type: ignore[arg-type]
        conftest._acl_wu2c_lock_tracked_files(config)  # type: ignore[arg-type]
    assert "already owns the lock" in caplog.text
    conftest.pytest_unconfigure(None)  # type: ignore[arg-type]
    assert tuple(_mode(p) for p in paths) == (0o755, 0o644)
    assert not _tfl.owner_file(paths).exists()
