"""Probe tests run ONLY by tests/test_tracked_file_lock.py in a real ``-n 2``
session (underscore name: never collected by the normal suite)."""

import os
import stat

import pytest

from tests import _tracked_file_lock as _tfl


@pytest.mark.parametrize("n", range(8))
def test_probe_locked(n: int) -> None:
    for path in _tfl.tracked_files():
        assert not stat.S_IMODE(path.stat().st_mode) & 0o222, path


def test_probe_write_is_refused() -> None:
    path = _tfl.tracked_files()[0]
    with pytest.raises(PermissionError):
        with path.open("a") as handle:
            handle.write("# a test mutating a tracked file\n")
    assert os.access(path, os.W_OK) is False
