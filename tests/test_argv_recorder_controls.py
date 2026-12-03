"""Positive controls for the argv recorder (``tests/_argv_recorder.py``).

The recorder's guarantee is "every external command a script runs through ``PATH``
is recorded, and six known spellings that skip ``PATH`` are refused". That holds
only if (a) an undeclared command is noticed, (b) the script really ran under a
``PATH`` that holds the shim directory alone, and (c) each of the six spellings is
refused statically. Other spellings that skip ``PATH`` are a declared limit, listed
in ``tests/_argv_recorder.py``. Each property below
is checked on a tiny script, so removing the property turns a test RED:

* (a) neuter: ``command_not_found_handle`` records nothing -> the unknown-command
  control fails.
* (b) neuter: the harness ``PATH`` gets ``/usr/bin:/bin`` appended -> ``run_script``
  refuses to return, and the PATH control fails.
* (c) neuter: drop a shape from ``bypass_shapes`` -> that shape's control fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._argv_recorder import Run, bypass_shapes, run_script

TOKEN = "hvs.FAKE-CONTROL-TOKEN-0123456789"


def _run(tmp_path: Path, text: str) -> Run:
    return run_script(
        tmp_path,
        text,
        script_name="probe.sh",
        passthrough=("date",),
        fakes={},
        env={"VAULT_TOKEN": TOKEN},
    )


class TestUndeclaredCommandIsNoticed:
    def test_an_undeclared_command_lands_in_unknown_and_fails(
        self, tmp_path: Path
    ) -> None:
        run = _run(tmp_path, 'nosuchtool --token "${VAULT_TOKEN}"\n')
        assert run.unknown == ["nosuchtool"]
        assert run.returncode == 127
        assert run.calls == []

    def test_a_declared_command_is_recorded_not_unknown(self, tmp_path: Path) -> None:
        run = _run(tmp_path, "date +%Y >/dev/null\n")
        assert run.unknown == []
        assert [(c.name, c.argv) for c in run.calls] == [("date", ["+%Y"])]

    def test_a_real_binary_that_is_not_declared_is_unknown_too(
        self, tmp_path: Path
    ) -> None:
        run = _run(tmp_path, "uname -s\n")  # /usr/bin/uname exists but is not a shim
        assert run.unknown == ["uname"]


class TestHarnessPathIsTheShimDirectoryOnly:
    def test_the_script_sees_exactly_the_shim_directory(self, tmp_path: Path) -> None:
        run = _run(tmp_path, 'printf "%s" "${PATH}"\n')  # printf is a builtin
        assert run.path == str(tmp_path / "shims")
        assert run.stdout == str(tmp_path / "shims")


class TestTheStaticHalfIsNeeded:
    """Why the static refusal exists: these spellings run a real binary, record
    NOTHING and are not unknown either, so only the text scan can see them."""

    def test_command_p_runs_the_real_binary_unrecorded(self, tmp_path: Path) -> None:
        run = _run(tmp_path, 'command -p date +"${VAULT_TOKEN}" >/dev/null\n')
        assert run.returncode == 0
        assert run.calls == [] and run.unknown == []


#: the six spellings the round-7 review planted, each putting a token on a real
#: host argv with the recorder blind to it
BYPASSES = {
    "command -p": 'command -p date +"${VAULT_TOKEN}"',
    "quoted absolute path": '"/usr/bin/date" +"${VAULT_TOKEN}"',
    "single-quoted absolute path": "'/usr/bin/date' +\"${VAULT_TOKEN}\"",
    "hash -p": 'hash -p /usr/bin/date date; date +"${VAULT_TOKEN}"',
    "PATH assignment on the command": 'PATH=/usr/bin:$PATH date +"${VAULT_TOKEN}"',
    "PATH export": "export PATH=/usr/bin:$PATH",
    "variable holding a path": 'E=/usr/bin/date; "$E" +"${VAULT_TOKEN}"',
    "braced variable": 'E=/usr/bin/date\n"${E}" +"${VAULT_TOKEN}"',
    "bare variable": "E=/usr/bin/date; $E +x",
    "exec of a variable": 'exec "$E" +x',
    "eval": 'eval "/usr/bin/da""te +${VAULT_TOKEN}"',
    "unquoted absolute path": '/usr/bin/date +"${VAULT_TOKEN}"',
}


@pytest.mark.parametrize("shape", sorted(BYPASSES))
def test_each_of_the_six_bypass_spellings_is_refused(shape: str) -> None:
    assert bypass_shapes(BYPASSES[shape] + "\n") != [], shape


#: ordinary shell the recorded scripts use: none of it may be refused
BENIGN = [
    'kubectl -n "$NS" exec "$pod" -c app -- ls',
    'if [[ "${a}" == "x" && "${b}" -eq 1 || "${c}" ]]; then',
    'echo "summary: $PASS passed | $FAIL failed ; $SKIP skipped"',
    "# eval PATH=/usr/bin command -p hash -p /usr/bin/date",
    'kubectl exec pod -- sh -c "exec vault \\"\\$@\\""',
    "command -v kubectl >/dev/null || exit 1",
    'echo "${PATHS_SEEN}" "${EVALUATED}" eval-memory-modes',
    'VAULT_PATH=/x; printf "%s" "$VAULT_PATH"',
]


@pytest.mark.parametrize("line", BENIGN)
def test_ordinary_shell_is_not_refused(line: str) -> None:
    assert bypass_shapes(line + "\n") == [], line


def test_a_named_variable_can_be_allowed_and_others_still_are_not() -> None:
    text = '"${PYTHON}" -m mod\n"$OTHER" -x\n'
    assert bypass_shapes(text, allow_variables=("PYTHON",)) == ["variable as command"]
    assert bypass_shapes(text) == ["variable as command"] * 2
