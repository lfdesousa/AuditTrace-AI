"""RUN8-C (F29): ``scripts/check-vault-injector.sh`` judges the injector by the
size of kubectl's output instead of its content.

Under ``set -euo pipefail`` the health test ``echo "$mutated" | grep -q ...``
takes SIGPIPE when the output is larger than the pipe buffer (``grep -q`` exits
at the first match while ``echo`` is still writing): the pipeline status is 141
and a healthy injector is reported unhealthy (exit 2). Two neighbouring defects:
the sidecar test is a substring match (``vault-agent-init`` alone passes), and
an output with no ``name:`` line ends the script with 1 ("could not run") because
the FAIL-branch listing's ``grep`` finds nothing under ``set -e``.

These tests run the REAL script under real ``bash`` with a fake ``kubectl`` (no
cluster) that prints a prepared output. The result is decided by the output
size and content, never by timing: ``timeout=`` on the subprocess is a safety
stop only, never an assertion.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests._hermetic_env import hermetic_env

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check-vault-injector.sh"

# 4 MiB, far above the 64 KiB pipe buffer: the size, not timing, decides.
FILLER_BYTES = 4 * 1024 * 1024

_KUBECTL = """#!/usr/bin/env bash
# fake kubectl: `get` follows FAKE_GET_RC; `apply` prints the prepared output.
for arg in "$@"; do
    case "$arg" in
        get) exit "${FAKE_GET_RC:-0}" ;;
        apply) cat >/dev/null; cat "$FAKE_APPLY_OUTPUT"; exit 0 ;;
    esac
done
exit 0
"""

INJECTED = """\
spec:
  initContainers:
  - name: vault-agent-init
    image: hashicorp/vault
  containers:
  - name: probe
  - name: vault-agent
    image: hashicorp/vault
"""


@pytest.fixture
def probe(tmp_path: Path):
    """Run the real script; return (returncode, stderr)."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    kubectl = stubs / "kubectl"
    kubectl.write_text(_KUBECTL)
    kubectl.chmod(0o755)
    bash_env = tmp_path / "bash_env.sh"
    bash_env.write_text(f'export PATH="{stubs}:$PATH"\n')
    output = tmp_path / "apply-output.yaml"

    def run(apply_output: str, *, get_rc: int = 0) -> tuple[int, str]:
        output.write_text(apply_output)
        base = {
            "PATH": "/usr/bin:/bin",
            "BASH_ENV": str(bash_env),
            "HOME": str(tmp_path),
            "FAKE_APPLY_OUTPUT": str(output),
            "FAKE_GET_RC": str(get_rc),
        }
        proc = subprocess.run(
            ["bash", str(SCRIPT)],
            capture_output=True,
            text=True,
            env=hermetic_env(base),
            cwd=tmp_path,
            timeout=120,
        )
        return proc.returncode, proc.stderr

    return run


def test_c1_injected_with_large_output_is_healthy(probe) -> None:
    """T-C1: both names on the first lines, 4 MiB of filler after them: exit 0."""
    filler = "# " + "x" * 78 + "\n"
    padding = filler * (FILLER_BYTES // len(filler))
    code, err = probe(INJECTED + padding)
    assert code == 0, err


def test_c2_injected_small_output_is_healthy(probe) -> None:
    """T-C2: positive control, no filler."""
    code, err = probe(INJECTED)
    assert code == 0, err


def test_c3_no_injection_is_unhealthy(probe) -> None:
    """T-C3: a pod admitted without any sidecar: exit 2."""
    code, _ = probe("spec:\n  containers:\n  - name: probe\n")
    assert code == 2


def test_c4_init_container_only_is_unhealthy(probe) -> None:
    """T-C4: ``vault-agent-init`` alone must not satisfy the ``vault-agent`` test."""
    code, _ = probe(
        "spec:\n  initContainers:\n  - name: vault-agent-init\n  containers:\n"
        "  - name: probe\n"
    )
    assert code == 2


def test_c5_output_without_any_name_line_is_unhealthy(probe) -> None:
    """T-C5: nothing to list must still end with exit 2, not 1 ("could not run")."""
    code, _ = probe("kind: Pod\n")
    assert code == 2


def test_c6_unreachable_cluster_could_not_run(probe) -> None:
    """T-C6: ``kubectl get pods`` failing keeps the exit-1 contract."""
    code, _ = probe(INJECTED, get_rc=1)
    assert code == 1
