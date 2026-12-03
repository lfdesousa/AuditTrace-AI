"""A recorder for every external command a shell script runs THROUGH ``PATH``.

Used by the "no secret on any argv" tests. The script runs under a ``PATH`` that
holds ONLY a shim directory: one shim per external command the script is allowed
to call. A shim records its argv (NUL-separated) and then either execs the real
tool (a *pass-through* shim) or answers from a fake body (a *fake* shim, which can
also capture its stdin). A command that is NOT in the shim directory reaches the
shell's ``command_not_found_handle``, which records the name and fails: an unknown
command is therefore a test failure (``Run.unknown``), so the declared command
list cannot silently be incomplete.

Positive controls live in ``tests/test_argv_recorder_controls.py``: an undeclared
command lands in ``Run.unknown``, and the harness ``PATH`` is exactly the shim
directory (``run_script`` refuses to return otherwise).

A command that reaches a real binary WITHOUT going through ``PATH`` would bypass
every shim; :func:`bypass_shapes` scans a script's text for each such spelling
(absolute path, quoted or not; ``command -p``; ``hash -p``; any ``PATH``
assignment; a variable invoked as a command; ``eval``) so a test can refuse it
(the static half of the same guarantee).

DECLARED LIMIT (review r8, 2026-12-03). The static half refuses the six spellings
above and nothing else. Measured: these spellings reach a real binary with no
record and are NOT refused: ``( exec -a x /abs )``, ``${!x}``, an alias or a
function wrapping an absolute path (``{ /abs; }``), ``if /abs``, a brace group,
``read -r PATH``, ``printf -v PATH``, ``BASH_CMDS[name]=``, ``$'/abs'``,
``${E:-}``, ``(cd /dir && ./cmd)``, ``! /abs``, ``time /abs``, and ``declare -n``
naming PATH. So the guarantee is: every command the script reaches THROUGH ``PATH``
is recorded, and the six spellings are refused. A script written to evade the
recorder can; the suite guards against accidental bypass in the scanned scripts,
not against an adversarial script. A runtime execve trace would close this; it
was not chosen (operator, 2026-12-03).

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
    #: the ``PATH`` the script ran under, as the harness saw it
    path: str = ""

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
        'printf \'%s\' "${PATH}" > "${REC}/path"\n'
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
    path_file = rec / "path"
    seen_path = path_file.read_text() if path_file.exists() else ""
    # the guarantee "every command is a shim" holds only if PATH is the shim dir alone
    assert seen_path == str(shim_dir), (
        f"harness PATH is {seen_path!r}, not the shim dir"
    )
    return Run(proc.returncode, proc.stdout, proc.stderr, calls, unknown, seen_path)


_SEP = r"(?:^|[;&|(`]|\$\(|\bthen\b|\bdo\b|\belse\b|\b(?:exec|command|env|sudo)\b)"

#: ``/abs/path`` or ``"/abs/path"`` or ``'/abs/path'`` in command position
_ABS_CMD = re.compile(_SEP + r"""\s*["']?(/[A-Za-z0-9_./-]+)""")
#: a variable expansion (``$E``, ``"$E"``, ``"${E}"``) in command position, bare
#: or right after a command-position ``exec`` / ``command`` / ``env`` / ``sudo``
#: (``kubectl exec "$pod"`` is an argument, not a command, and is not matched)
_VAR_CMD = re.compile(
    r"(?:^|[;&|(`]|\$\(|\bthen\b|\bdo\b|\belse\b)\s*"
    r"""(?:(?:exec|command|env|sudo)\s+)?["']?"""
    r"""\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)["']?(?=\s|$)"""
)
_BARE_VAR_STRING = re.compile(r'"\$\{?\w+\}?"')
#: a double-quoted string: ``&`` / ``|`` / ``;`` inside it are text, not separators
_DQ_STRING = re.compile(r'"[^"]*"')
#: ``[[ ... ]]`` tests hold ``&&`` / ``||`` that are not command separators
_TEST_EXPR = re.compile(r"\[\[.*?\]\]")
_SHAPES = (
    ("command -p", re.compile(r"\bcommand\s+-[A-Za-z]*p")),
    ("hash -p", re.compile(r"\bhash\s+-[A-Za-z]*p")),
    ("PATH assignment", re.compile(r"(?<![A-Za-z0-9_])PATH\s*\+?=")),
    ("eval", re.compile(r"(?<![\w-])eval(?![\w-])")),
)


def _mask_text(match: re.Match[str]) -> str:
    """Blank a quoted string unless it is a lone variable or runs a command."""
    word = match.group(0)
    if _BARE_VAR_STRING.fullmatch(word) or "$(" in word or "`" in word:
        return word
    return '""'


def bypass_shapes(text: str, *, allow_variables: Sequence[str] = ()) -> list[str]:
    """Spellings in the script's non-comment lines that reach a real binary
    without going through the shim ``PATH``: an absolute-path command (quoted or
    not; returned as the path), ``command -p``, ``hash -p``, any ``PATH``
    assignment, a variable invoked as a command, and ``eval``. In-pod strings (an
    argument after ``--``) are not command position and are not reported.
    ``allow_variables`` names variables the caller has shown to resolve to a shim
    (each use is a decision made in the calling test, not a default)."""
    found: list[str] = []
    # a backslash-continued line is ONE command: its tail is arguments, not a command
    for raw in re.sub(r"\\\n\s*", " ", text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        found += [m.group(1) for m in _ABS_CMD.finditer(line)]
        for label, pattern in _SHAPES:
            found += [label for _ in pattern.finditer(line)]
        scan = _DQ_STRING.sub(_mask_text, _TEST_EXPR.sub(" ", line))
        for match in _VAR_CMD.finditer(scan):
            name = re.search(r"\w+", match.group(0).split("$", 1)[1])
            if not (name and name.group(0) in allow_variables):
                found.append("variable as command")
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
