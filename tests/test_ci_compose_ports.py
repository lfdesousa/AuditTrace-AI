"""The ``compose-e2e`` job publishes Traefik on host 8443, never on host 443.

On 2026-12-25 something on the GitHub-hosted runner held host 443 and the job
failed with ``failed to bind host port 0.0.0.0:443/tcp: address already in
use``. The fix is CI-only; the base compose file keeps ``443:443``.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._compose_yaml import Tagged, load_compose, merged_ports
from tests._hermetic_env import hermetic_env

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_COMPOSE = REPO_ROOT / "docker-compose.yml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "e2e-compose.yml"
CI_BASE_URL = "https://localhost:8443"
SMOKE_SCRIPTS = ("test-health.sh", "test-chat-completion.sh", "test-models.sh")


def _job() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["compose-e2e"]


def _step_index(marker: str) -> int:
    found = [
        i for i, s in enumerate(_job()["steps"]) if marker in str(s.get("run", ""))
    ]
    assert len(found) == 1, f"expected exactly one step running {marker!r}: {found}"
    return found[0]


def _ci_files() -> list[Path]:
    """The file set the job itself uses, so dropping the overlay is caught."""
    return [REPO_ROOT / name for name in _job()["env"]["COMPOSE_FILE"].split(":")]


def test_ci_file_set_publishes_8443_and_not_443() -> None:
    """Neuter: drop ``!override`` -> 443 comes back -> RED."""
    ports = merged_ports(_ci_files(), "traefik")
    assert sorted(ports) == ["8080:8080", "8443:443"]


def test_base_compose_still_publishes_443() -> None:
    """Neuter: move the base file to 8443 -> RED."""
    ports = load_compose(BASE_COMPOSE)["services"]["traefik"]["ports"]
    assert not isinstance(ports, Tagged)
    assert ports == ["443:443", "8080:8080"]


def test_every_localhost_url_in_the_job_uses_8443() -> None:
    """Neuter: put ``https://localhost/health`` back in the wait loop -> RED."""
    job = _job()
    text = yaml.safe_dump(job)
    ports = re.findall(r"https?://localhost(?::(\d+))?", text)
    assert ports and set(ports) == {"8443"}, ports
    wait = job["steps"][_step_index("/health")]["run"]
    assert f"{CI_BASE_URL}/health" in wait


@pytest.mark.parametrize("script", SMOKE_SCRIPTS)
def test_smoke_step_receives_the_8443_base_url(script: str) -> None:
    """Neuter: delete ``AUDITTRACE_BASE_URL`` from the job env -> RED."""
    job = _job()
    step = job["steps"][_step_index(f"tests/integration/compose/{script}")]
    env = {**job.get("env", {}), **step.get("env", {})}
    assert env.get("AUDITTRACE_BASE_URL") == CI_BASE_URL


def test_port_diagnostic_runs_before_the_stack_comes_up() -> None:
    """Neuter: delete the step, or move it after the bring-up -> RED."""
    assert _step_index("ss -ltnp") < _step_index("docker compose up")


@pytest.mark.parametrize(
    "fake_sudo",
    [
        pytest.param("#!/bin/sh\nexit 1\n", id="sudo-fails"),
        pytest.param('#!/bin/sh\necho "args: $*"\n', id="sudo-works"),
    ],
)
def test_port_diagnostic_never_fails_the_job(tmp_path: Path, fake_sudo: str) -> None:
    """Runs the real step text the way Actions does (``bash -e``).

    Neuter: remove ``|| true`` -> the ``sudo-fails`` case is RED.
    """
    sudo = tmp_path / "sudo"
    sudo.write_text(fake_sudo, encoding="utf-8")
    sudo.chmod(0o755)
    script = _job()["steps"][_step_index("ss -ltnp")]["run"]
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        # hermetic_env keeps the suite's shim dir first; the fake sudo is next.
        env=hermetic_env(
            base={"PATH": os.pathsep.join([str(tmp_path), "/usr/bin", "/bin"])}
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if "echo" in fake_sudo:
        # Also proves the fake sudo is the one that ran.
        assert "sport = :443" in result.stdout and "sport = :8443" in result.stdout
