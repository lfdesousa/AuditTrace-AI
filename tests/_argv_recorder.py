"""A recorder for EVERY external command a shell script runs.

Used by the "no secret on any argv" tests. The script runs under a ``PATH`` that
holds ONLY a shim directory: one shim per external command the script is allowed
to call. A shim records its argv (NUL-separated) and then either execs the real
tool (a *pass-through* shim) or answers from a fake body (a *fake* shim, which can
also capture its stdin). A command that is NOT in the shim directory reaches the
shell's ``command_not_found_handle``, which records the name and fails: an unknown
command is therefore a test failure (``Run.unknown``), so the declared command
list cannot silently be incomplete.

A command named by an ABSOLUTE path would bypass ``PATH``; :func:`absolute_path_commands`
scans a script's text for that shape so a test can refuse it (the static half of
the same guarantee).

The shim files, the harness and the script live in a temp directory; the Python
test spawns ``bash <harness>`` through the suite's hermetic env, and the harness
narrows ``PATH`` itself (so the suite's cluster-tool guard, which watches the
Python-level spawn, sees an ordinary child).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from tests._hermetic_env import hermetic_env

_BASH = shutil.which("bash") or "/bin/bash"

#: Records one call: ``call.<epoch-ns>.<pid>.<random>.{argv,stdin}`` under $REC.
#: ``printf``/``read`` are builtins, so the recorder itself spawns nothing.
_RECORD = r"""
f="${REC}/call.${EPOCHREALTIME/./}.$$.${RANDOM}"
printf '%s\0' "${0##*/}" "$@" > "${f}.argv"
"""

_CAPTURE_STDIN = r"""
IFS= read -r -d '' _in || true
printf '%s' "${_in}" > "${f}.stdin"
"""


@dataclass(frozen=True)
class Call:
    name: str
    argv: list[str]
    stdin: str | None

    @property
    def words(self) -> list[str]:
        """The command's own arguments (``name`` excluded)."""
        return self.argv


@dataclass(frozen=True)
class Run:
    returncode: int
    stdout: str
    stderr: str
    calls: list[Call]
    unknown: list[str] = field(default_factory=list)

    def called(self, name: str) -> list[Call]:
        return [c for c in self.calls if c.name == name]


def _write_shim(path: Path, body: str) -> None:
    path.write_text(f"#!{_BASH}\n{body}")
    path.chmod(0o755)


def build_shims(
    shim_dir: Path,
    passthrough: Sequence[str],
    fakes: Mapping[str, str],
    capture_stdin: Sequence[str] = (),
) -> None:
    """Write the shim directory. ``passthrough`` commands record then exec the
    real tool (resolved NOW, from the test's own PATH); ``fakes`` map a command
    name to a bash body that runs after the record; ``capture_stdin`` names the
    fakes whose stdin is recorded too."""
    shim_dir.mkdir(parents=True, exist_ok=True)
    for name in passthrough:
        real = shutil.which(name)
        assert real, f"the test needs a real {name!r} on PATH"
        _write_shim(shim_dir / name, _RECORD + f'exec "{real}" "$@"\n')
    for name, body in fakes.items():
        pre = _RECORD + (_CAPTURE_STDIN if name in capture_stdin else "")
        _write_shim(shim_dir / name, pre + body + "\nexit 0\n")


def run_script(
    root: Path,
    script_text: str,
    *,
    script_name: str,
    passthrough: Sequence[str],
    fakes: Mapping[str, str],
    capture_stdin: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    args: Sequence[str] = (),
    files: Mapping[str, str] | None = None,
    timeout: int = 180,
) -> Run:
    """Run ``script_text`` under the recording shims and return what happened."""
    shim_dir = root / "shims"
    rec = root / "rec"
    rec.mkdir()
    build_shims(shim_dir, passthrough, fakes, capture_stdin)
    script = root / script_name
    script.write_text(script_text)
    for name, text in (files or {}).items():  # siblings the script sources
        (root / name).write_text(text)
    harness = root / "harness.sh"
    harness.write_text(
        f'export PATH="{shim_dir}"\n'
        "command_not_found_handle() {\n"
        '  printf \'%s\\n\' "$1" >> "${REC}/unknown"\n'
        "  return 127\n"
        "}\n"
        "export -f command_not_found_handle\n"
        f'"{_BASH}" "{script}" "$@"\n'
    )
    child_env = hermetic_env(REC=str(rec), **dict(env or {}))
    proc = subprocess.run(
        [_BASH, str(harness), *args],
        env=child_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    calls: list[Call] = []
    for argv_file in sorted(rec.glob("call.*.argv")):
        raw = argv_file.read_bytes().split(b"\0")[:-1]
        words = [w.decode() for w in raw]
        stdin_file = argv_file.with_suffix(".stdin")
        stdin = stdin_file.read_text() if stdin_file.exists() else None
        calls.append(Call(words[0], words[1:], stdin))
    unknown_file = rec / "unknown"
    unknown = unknown_file.read_text().split() if unknown_file.exists() else []
    return Run(proc.returncode, proc.stdout, proc.stderr, calls, unknown)


_CMD_POSITION = re.compile(
    r"""(?:^|[;&|(`]|\$\(|\bthen\b|\bdo\b|\belse\b|\b(?:exec|command|env|sudo)\b)
        \s*(/[A-Za-z0-9_./-]+)""",
    re.X,
)


def absolute_path_commands(text: str) -> list[str]:
    """Absolute-path words in COMMAND position of the script's non-comment lines
    (such a command bypasses the ``PATH`` shims). In-pod strings (an argument
    after ``--``) are not command position and are not reported."""
    found: list[str] = []
    # a backslash-continued line is ONE command: its tail is arguments, not a command
    for raw in re.sub(r"\\\n\s*", " ", text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for match in _CMD_POSITION.finditer(line):
            found.append(match.group(1))
    return found


def leaks(run: Run, secrets: Sequence[str]) -> list[str]:
    """Where a secret shows outside a recorded stdin: ANY recorded command's argv,
    the script's stdout, or its stderr."""
    out: list[str] = []
    for i, call in enumerate(run.calls):
        for secret in secrets:
            if any(secret in arg for arg in call.argv):
                out.append(f"{call.name} argv[{i}] carries {secret[:14]}...")
    for secret in secrets:
        if secret in run.stdout + run.stderr:
            out.append(f"output carries {secret[:14]}...")
    return out
