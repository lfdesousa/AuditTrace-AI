"""``scripts/setup-vault.sh`` refuses to act on a cluster it was not told to expect.

2026-12-13: an operator terminal carried a ``KUBECONFIG`` for another cluster, so
every Vault command of a whole afternoon reached the wrong Vault. The script acts
on whatever ``kubectl`` reaches, so it now needs an expected target before any
cluster or Vault call: ``AUDITTRACE_EXPECTED_NODE`` (a node name that must be in the
live node list) and/or ``AUDITTRACE_EXPECTED_CONTEXT`` (the live current context).
At least one is required; every one that is set must match; anything else (unset,
mismatch, ``kubectl`` failing) exits 2 with a message and NO Vault call.

The script runs in bash against the recording PATH shims of ``tests/_argv_recorder``:
``kubectl`` is a fake that answers the two guard reads from the test's environment
and records everything; any ``kubectl ... exec`` is a Vault call. Mocks: no cluster
is reached.

Falsifiability: ``test_neutered_guard_lets_the_wrong_node_through`` runs the same
wrong-node case against a copy of the script with the guard block removed and shows
the Vault call goes through (the refusal tests would be red).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests._argv_recorder import Call, Run, run_script

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-vault.sh"
TOKEN = "hvs.FAKE-GUARD-TOKEN-0123456789abcdef"

_KUBECTL = r"""
case "$*" in
  *"config current-context"*) [ -n "${FAKE_FAIL:-}" ] && exit 1; echo "${FAKE_CONTEXT}" ;;
  *"get nodes"*) [ -n "${FAKE_FAIL:-}" ] && exit 1; echo "${FAKE_NODES}" ;;
  *" exec "*) echo '{"sealed": false}' ;;
esac
"""

PASSTHROUGH = (
    "base64",
    "cat",
    "cut",
    "dirname",
    "grep",
    "python3",
    "sed",
    "sort",
    "tr",
)


def _run(
    tmp_path: Path,
    env: dict[str, str],
    script_text: str | None = None,
) -> Run:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    base = {
        "VAULT_TOKEN": TOKEN,
        "SECRETS_DIR": str(secrets),
        "FAKE_NODES": "node-laptop",
        "FAKE_CONTEXT": "ctx-laptop",
    }
    return run_script(
        tmp_path,
        script_text if script_text is not None else SCRIPT.read_text(),
        script_name="setup-vault.sh",
        passthrough=PASSTHROUGH,
        fakes={"kubectl": _KUBECTL},
        capture_stdin=("kubectl",),
        env={**base, **env},
    )


def _vault_calls(run: Run) -> list[Call]:
    return [c for c in run.calls if c.name == "kubectl" and "exec" in c.argv]


def _assert_refused(run: Run, needle: str) -> None:
    assert run.unknown == []
    assert run.returncode == 2, (run.returncode, run.stderr)
    assert needle in run.stderr
    assert _vault_calls(run) == [], "a Vault call happened before the refusal"
    assert all(TOKEN not in (c.stdin or "") for c in run.calls)


def test_unset_target_is_refused_before_any_kubectl_call(tmp_path: Path) -> None:
    run = _run(tmp_path, {})
    _assert_refused(run, "AUDITTRACE_EXPECTED_NODE")
    assert [c for c in run.calls if c.name == "kubectl"] == []


def test_empty_target_values_count_as_unset(tmp_path: Path) -> None:
    run = _run(
        tmp_path, {"AUDITTRACE_EXPECTED_NODE": "", "AUDITTRACE_EXPECTED_CONTEXT": ""}
    )
    _assert_refused(run, "AUDITTRACE_EXPECTED_NODE")
    assert [c for c in run.calls if c.name == "kubectl"] == []


def test_wrong_node_is_refused_before_any_vault_call(tmp_path: Path) -> None:
    run = _run(tmp_path, {"AUDITTRACE_EXPECTED_NODE": "node-rig"})
    _assert_refused(run, "node-rig")
    assert "node-laptop" in run.stderr, "the message must name the live node"


def test_right_node_proceeds_to_the_vault_calls(tmp_path: Path) -> None:
    run = _run(tmp_path, {"AUDITTRACE_EXPECTED_NODE": "node-laptop"})
    assert run.unknown == []
    assert _vault_calls(run), "the guard passed but the script never reached Vault"
    assert "refusing" not in run.stderr.lower()


def test_one_of_several_live_nodes_matches(tmp_path: Path) -> None:
    run = _run(
        tmp_path,
        {"AUDITTRACE_EXPECTED_NODE": "node-b", "FAKE_NODES": "node-a node-b"},
    )
    assert _vault_calls(run)


def test_node_name_is_matched_whole_not_as_a_substring(tmp_path: Path) -> None:
    run = _run(
        tmp_path,
        {"AUDITTRACE_EXPECTED_NODE": "node", "FAKE_NODES": "node-laptop"},
    )
    _assert_refused(run, "node")


def test_wrong_context_is_refused_before_any_vault_call(tmp_path: Path) -> None:
    run = _run(tmp_path, {"AUDITTRACE_EXPECTED_CONTEXT": "ctx-rig"})
    _assert_refused(run, "ctx-rig")
    assert "ctx-laptop" in run.stderr


def test_right_context_alone_proceeds(tmp_path: Path) -> None:
    run = _run(tmp_path, {"AUDITTRACE_EXPECTED_CONTEXT": "ctx-laptop"})
    assert _vault_calls(run)


def test_every_target_that_is_set_must_match(tmp_path: Path) -> None:
    run = _run(
        tmp_path,
        {
            "AUDITTRACE_EXPECTED_NODE": "node-laptop",
            "AUDITTRACE_EXPECTED_CONTEXT": "ctx-rig",
        },
    )
    _assert_refused(run, "ctx-rig")


def test_kubectl_failing_is_a_refusal_not_a_pass(tmp_path: Path) -> None:
    run = _run(tmp_path, {"AUDITTRACE_EXPECTED_NODE": "node-laptop", "FAKE_FAIL": "1"})
    _assert_refused(run, "node-laptop")


def _without_guard(text: str) -> str:
    stripped, n = re.subn(
        r"# --- target guard.*?# --- end target guard[^\n]*\n", "", text, flags=re.S
    )
    assert n == 1, "the guard block markers are missing from setup-vault.sh"
    return stripped


def test_guard_block_is_delimited_and_precedes_every_vault_call() -> None:
    text = SCRIPT.read_text()
    guard_end = text.index("# --- end target guard")
    first_call = min(
        text.index(marker)
        for marker in ("vault_exec status", "vault_exec secrets", "cm_get '")
    )
    assert guard_end < first_call


def test_neutered_guard_lets_the_wrong_node_through(tmp_path: Path) -> None:
    neutered = _without_guard(SCRIPT.read_text())
    run = _run(tmp_path, {"AUDITTRACE_EXPECTED_NODE": "node-rig"}, neutered)
    assert _vault_calls(run), "without the guard the wrong-node run reaches Vault"
    with pytest.raises(AssertionError):
        _assert_refused(run, "node-rig")
