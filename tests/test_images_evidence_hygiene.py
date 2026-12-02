"""IMAGES-AUDITED (review r1 B2) -- the committed evidence of this item names no private
path: no home directory, no agent scratch directory, no uid or session id.

The scan reads the files git tracks under ``evidence/2026-12-01-images-audited`` (the
gitignored ``*.log`` files are local scratch, never committed, and are not read). It
fails on a directory that holds nothing to scan (a guard over zero files is no guard).

Round 3 (A-r2-1) widened it to ``~/...``, ``/Users/``, ``/root/``, ``/run/user/<uid>`` and
``C:\\Users\\``; dropping any of those alternatives turns its parametrised case RED.

Neuters: add a home path to a tracked evidence file -> the first test RED; drop the home
pattern from ``PRIVATE`` -> the parametrised test RED.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence" / "2026-12-01-images-audited"
PRIVATE = re.compile(
    r"/home/[A-Za-z0-9_.-]+|/tmp/claude-|claude-\d{3,}|/scratchpad/"
    r"|~/[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|/root/|/run/user/\d+"
    r"|[A-Za-z]:\\Users\\"
)


def tracked(directory: Path) -> list[Path]:
    out = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-C", str(directory), "ls-files", "-z", "--", "."],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [directory / name for name in out.split("\0") if name]


def offenders(files: list[Path]) -> list[str]:
    found: list[str] = []
    for path in files:
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if PRIVATE.search(line):
                found.append(f"{path.name}:{number}")
    return found


def test_the_committed_evidence_names_no_private_path() -> None:
    files = tracked(EVIDENCE)
    assert len(files) >= 8, files  # the item's evidence files; zero or few = no guard
    assert offenders(files) == []


@pytest.mark.parametrize(
    "text",
    [
        "/home/someone/work/x",
        "/tmp/claude-1000/s/scratchpad/y",
        "uid claude-1000 ran it",
        "see /x/scratchpad/y",
        "~/work/some-private-dir/x.md",
        "/Users/alice/work/x",
        "/root/work/x",
        "/run/user/1000/x",
        "C:\\Users\\alice\\x",
    ],
)
def test_each_private_shape_is_flagged(tmp_path: Path, text: str) -> None:
    sample = tmp_path / "e.txt"
    sample.write_text(f"ok\n{text}\n")
    assert offenders([sample]) == ["e.txt:2"]
