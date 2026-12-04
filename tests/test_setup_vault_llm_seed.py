"""LC-5 / M3-WU-4 -- ``scripts/setup-vault.sh`` seeds ``kv/audittrace/llm/api-key``
through STDIN (``vault kv put ... api_key=-``), never with the value on argv.

The seed function is sliced out of the script and run in bash against a stub
``vault_exec_stdin`` that records its argv and the stdin it received, so what is
asserted is behaviour: the recorded argv never contains the key, the recorded
stdin is exactly the key (whitespace stripped), and a value outside
``ALLOW_LIST`` is refused (it is exported inside a single-quoted shell
template, PM-4, so the class must never contain a quote or a shell character).

The allow-list is ``^[A-Za-z0-9._~+/=-]{20,512}$`` (RFC 6750 b64token
alphabet, bounded). It is extracted from the script text and exercised by the
table of cases below in Python (``re.fullmatch``, never ``re.match`` with ``$``,
which accepts a trailing newline) and in bash ``[[ =~ ]]``.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest

from tests._hermetic_env import hermetic_env

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-vault.sh"
KEY = "Ab1" * 16  # 48 chars, [A-Za-z0-9]; low-entropy fake (never a real key)
ALLOW_LIST = r"^[A-Za-z0-9._~+/=-]{20,512}$"

#: (label, value, accepted): the quote/shell-character rows, the length bounds on
#: both sides (accepted at exactly 20 and 512, refused at 19 and 513) and the
#: trailing-newline case. Values are low-entropy fakes.
CASES = [
    ("alnum48", KEY, True),
    ("b64token80", ("Ab1._~+/=-" * 9)[:80], True),
    ("single-quote", KEY[:-1] + "'", False),
    ("space", KEY[:-1] + " ", False),
    ("dollar", KEY[:-1] + "$", False),
    ("backtick", KEY[:-1] + "`", False),
    ("double-quote", KEY[:-1] + '"', False),
    ("backslash", KEY[:-1] + "\\", False),
    ("newline-inside", KEY[:20] + "\n" + KEY[20:], False),
    ("empty", "", False),
    ("19-chars", "A" * 19, False),
    ("20-chars", "A" * 20, True),
    ("512-chars", "A" * 512, True),
    ("513-chars", "A" * 513, False),
    ("valid-plus-trailing-newline", KEY + "\n", False),
]


def _function_source(name: str) -> str:
    text = SCRIPT.read_text()
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.M | re.S)
    assert m, f"{name} not found in setup-vault.sh"
    return m.group(0)


def _run(tmp_path: Path, secret_text: str | None, function_src: str | None = None):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    if secret_text is not None:
        (secrets / "llama-api-key.txt").write_text(secret_text)
    argv_log, stdin_log = tmp_path / "argv.log", tmp_path / "stdin.log"
    program = f"""
set -euo pipefail
SECRETS_DIR="{secrets}"
KV_MOUNT=kv
vault_exec_stdin() {{ printf '%s\\n' "$@" > "{argv_log}"; cat > "{stdin_log}"; }}
{function_src or _function_source("seed_kv_stdin")}
seed_kv_stdin llm/api-key api_key llama-api-key.txt
"""
    result = subprocess.run(
        ["bash", "-c", program],
        env=hermetic_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    argv = argv_log.read_text().splitlines() if argv_log.exists() else None
    stdin = stdin_log.read_text() if stdin_log.exists() else None
    return result, argv, stdin


def test_the_value_goes_through_stdin_and_never_on_argv(tmp_path):
    result, argv, stdin = _run(tmp_path, KEY + "\n")
    assert result.returncode == 0, result.stderr
    assert argv == ["kv", "put", "kv/audittrace/llm/api-key", "api_key=-"]
    assert stdin == KEY, "stdin must be the key with the trailing newline stripped"
    assert KEY not in "".join(argv) and KEY not in result.stdout + result.stderr


def test_whitespace_is_stripped_before_the_put(tmp_path):
    result, _argv, stdin = _run(tmp_path, f"  {KEY} \r\n\n")
    assert result.returncode == 0 and stdin == KEY


@pytest.mark.parametrize(
    "bad", ["short", KEY[:-1] + "!", KEY[:-1] + "'", KEY[:-1] + "$", KEY[:-1] + "`", ""]
)
def test_a_value_outside_the_alphabet_is_refused_and_nothing_is_sent(tmp_path, bad):
    result, argv, stdin = _run(tmp_path, bad + "\n")
    assert result.returncode != 0 and ALLOW_LIST in result.stderr
    assert argv is None and stdin is None, "a refused value must not reach vault"


@pytest.mark.parametrize("good", [KEY + "x", CASES[1][1], "a-b_c.d~e+f/g=" * 2])
def test_an_allow_listed_value_is_seeded_via_stdin(tmp_path, good):
    result, argv, stdin = _run(tmp_path, good + "\n")
    assert result.returncode == 0, result.stderr
    assert stdin == good and good not in "".join(argv)


def test_a_newline_inside_the_key_file_is_stripped_before_the_pattern_check(tmp_path):
    """Non-vacuous newline case: an INTERIOR newline survives ``$(<file)``, so only
    the whitespace strip lets this value through (the table's newline-inside row
    pins the pattern; this pins the strip). Trailing newlines would not prove it:
    command substitution drops them anyway."""
    split = CASES[1][1][:30] + "\n" + CASES[1][1][30:]
    result, _argv, stdin = _run(tmp_path, split + "\n")
    assert result.returncode == 0, result.stderr
    assert stdin == CASES[1][1] and "\n" not in stdin


def test_neuter_the_whitespace_strip_turns_the_interior_newline_case_red(tmp_path):
    """Neuter: read the file without ``tr`` -> the interior newline reaches the
    pattern check and the value is refused."""
    src = _function_source("seed_kv_stdin")
    anchor = "$(tr -d '[:space:]' < \"${SECRETS_DIR}/${file}\")"
    assert anchor in src
    neutered = src.replace(anchor, '$(cat "${SECRETS_DIR}/${file}")')
    split = CASES[1][1][:30] + "\n" + CASES[1][1][30:]
    result, argv, _stdin = _run(tmp_path, split + "\n", neutered)
    assert result.returncode != 0 and argv is None


def _script_pattern() -> str:
    m = re.search(r"=~ (\^\[[^\]]+\]\{\d+,\d+\}\$) \]\]", SCRIPT.read_text())
    assert m, "the allow-list pattern was not found in setup-vault.sh"
    return m.group(1)


def test_the_script_carries_the_allow_list_and_the_template_comment_states_it():
    assert _script_pattern() == ALLOW_LIST
    helpers = (
        SCRIPT.parents[1] / "charts/audittrace/templates/_helpers.tpl"
    ).read_text()
    assert ALLOW_LIST in helpers, "_helpers.tpl comment must state the allow-list"
    assert "[A-Za-z0-9]{48}" not in helpers
    assert "=~ ^[A-Za-z0-9]{48}$" not in SCRIPT.read_text()
    # PM-4 kept: the three exports stay single-quoted
    assert helpers.count("_API_KEY='{{ \"{{ .Data.data.api_key }}\" }}'") == 3


def _bash_accepts(pattern: str, value: str) -> bool:
    prog = f"[[ {shlex.quote(value)} =~ {pattern} ]]"
    return (
        subprocess.run(
            ["bash", "-c", prog], env=hermetic_env(), capture_output=True, timeout=30
        ).returncode
        == 0
    )


@pytest.mark.parametrize(("label", "value", "ok"), CASES, ids=[c[0] for c in CASES])
def test_allow_list_table_python_and_bash_agree(label, value, ok):
    pattern = _script_pattern()
    assert bool(re.fullmatch(pattern, value)) is ok, label
    assert _bash_accepts(pattern, value) is ok, label


@pytest.mark.parametrize(("label", "value", "ok"), [c for c in CASES if c[2]])
def test_every_accepted_value_survives_a_single_quoted_export(label, value, ok):
    prog = f"export K='{value}'; printf '%s' \"$K\""
    out = subprocess.run(
        ["sh", "-c", prog], env=hermetic_env(), capture_output=True, text=True
    )
    assert out.returncode == 0 and out.stdout == value


def test_neuter_quote_in_the_class_turns_the_quote_case_red():
    """Neuter: add ' to the class -> the single-quote row accepts."""
    neutered = _script_pattern().replace("[A-Za-z0-9", "[A-Za-z0-9'", 1)
    quote_row = next(c for c in CASES if c[0] == "single-quote")
    assert re.fullmatch(neutered, quote_row[1]), "the neutered class accepts a quote"
    assert not re.fullmatch(_script_pattern(), quote_row[1])


def test_neuter_re_match_with_dollar_accepts_a_trailing_newline():
    """Neuter (A1): re.match + $ accepts valid+newline; fullmatch refuses."""
    valid_nl = next(c for c in CASES if c[0] == "valid-plus-trailing-newline")[1]
    assert re.match(_script_pattern(), valid_nl), "re.match is the wrong instrument"
    assert not re.fullmatch(_script_pattern(), valid_nl)


def test_a_missing_file_is_a_visible_skip_not_a_silent_success(tmp_path):
    result, argv, _ = _run(tmp_path, None)
    assert result.returncode == 0 and "skipped" in result.stdout and argv is None


def test_the_script_calls_the_stdin_seed_for_the_llm_path_and_not_the_argv_seed():
    text = SCRIPT.read_text()
    assert "seed_kv_stdin llm/api-key api_key llama-api-key.txt" in text
    assert not re.search(r"^seed_kv llm/", text, re.M), (
        "the llama key must not go through argv-based seed_kv"
    )


def test_neuter_the_stdin_seed_to_argv_is_caught(tmp_path):
    """Neuter: pass the value on argv instead of stdin -> the stdin and
    no-key-on-argv assertions above fail."""
    src = _function_source("seed_kv_stdin")
    anchor = 'printf \'%s\' "${value}" | vault_exec_stdin kv put "${KV_MOUNT}/audittrace/${path}" "${key}=-" >/dev/null'
    assert anchor in src
    neutered = src.replace(
        anchor,
        'vault_exec_stdin kv put "${KV_MOUNT}/audittrace/${path}" "${key}=${value}" >/dev/null',
    )
    result, argv, stdin = _run(tmp_path, KEY + "\n", neutered)
    assert argv is not None and KEY in "".join(argv), (
        "the neutered seed leaks the value on argv"
    )
    assert stdin == ""
