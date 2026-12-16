"""Probe tests run ONLY by tests/test_tracked_file_lock.py in a real ``-n 2``
session (underscore name: never collected by the normal suite)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import _tracked_file_lock as _tfl


@pytest.fixture
def tracked(request: pytest.FixtureRequest) -> tuple[Path, ...]:
    root = request.config.getoption("tracked_file_lock_root", default=None)
    return _tfl.tracked_files(Path(root) if root else None)


@pytest.mark.parametrize("n", range(8))
def test_probe_locked(n: int, tracked: tuple[Path, ...]) -> None:
    for path in tracked:
        assert not path.stat().st_mode & 0o222, path


def test_probe_write_is_refused(tracked: tuple[Path, ...]) -> None:
    path = tracked[0]
    with pytest.raises(PermissionError):
        with path.open("a") as handle:
            handle.write("# a test mutating a tracked file\n")
    assert os.access(path, os.W_OK) is False


def test_probe_nested_pytest_keeps_the_outer_lock(
    request: pytest.FixtureRequest, tracked: tuple[Path, ...], tmp_path: Path
) -> None:
    """A real pytest started from inside the owning session (env inherited, as
    every nested pytest in the suite does, except a private TMPDIR) must not unlock the outer session.
    No owner file is forged here: it is the owning session's own."""
    root = request.config.getoption("tracked_file_lock_root", default=None)
    nested = subprocess.run(  # noqa: S603 - fixed argv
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
            "-n",
            "0",
            f"{Path(__file__)}::test_probe_write_is_refused",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        # A different TMPDIR: the owner file must not depend on it (review A7).
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert nested.returncode == 0, nested.stdout + nested.stderr
    for path in tracked:
        assert not path.stat().st_mode & 0o222, path
    with pytest.raises(PermissionError):
        with tracked[0].open("a") as handle:
            handle.write("# a test mutating a tracked file after a nested session\n")
