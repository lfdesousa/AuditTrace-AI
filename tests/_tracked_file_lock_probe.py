"""Probe tests run ONLY by tests/test_tracked_file_lock.py in a real ``-n 2``
session (underscore name: never collected by the normal suite)."""

import os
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
