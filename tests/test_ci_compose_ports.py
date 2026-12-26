"""The CI jobs that start the compose stack publish Traefik on host 8443, not 443.

The jobs are ``compose-e2e`` (``e2e-compose.yml``) and ``e2e`` (``e2e.yml``).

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
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SMOKE_OVERLAY = REPO_ROOT / "docker-compose.ci-ports.yml"
JOBS = {"compose-e2e": "e2e-compose.yml", "e2e": "e2e.yml"}
CI_BASE_URL = "https://localhost:8443"
SMOKE_SCRIPTS = ("test-health.sh", "test-chat-completion.sh", "test-models.sh")


def _job(name: str = "compose-e2e") -> dict[str, Any]:
    text = (WORKFLOWS / JOBS[name]).read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"][name]


def _step_index(marker: str, name: str = "compose-e2e") -> int:
    found = [
        i for i, s in enumerate(_job(name)["steps"]) if marker in str(s.get("run", ""))
    ]
    assert len(found) == 1, f"expected exactly one step running {marker!r}: {found}"
    return found[0]


def _ci_files(name: str) -> list[Path]:
    """The file set the job itself uses, so dropping the overlay is caught."""
    selected = _job(name).get("env", {}).get("COMPOSE_FILE", BASE_COMPOSE.name)
    return [REPO_ROOT / part for part in selected.split(":")]


@pytest.mark.parametrize("name", JOBS)
def test_ci_file_set_publishes_8443_and_not_443(name: str) -> None:
    """Neuter: drop ``!override`` -> 443 comes back -> RED."""
    ports = merged_ports(_ci_files(name), "traefik")
    assert sorted(ports) == ["8080:8080", "8443:443"]


def test_base_compose_still_publishes_443() -> None:
    """Neuter: move the base file to 8443 -> RED."""
    ports = load_compose(BASE_COMPOSE)["services"]["traefik"]["ports"]
    assert not isinstance(ports, Tagged)
    assert ports == ["443:443", "8080:8080"]


def test_untagged_overlay_ports_are_appended(tmp_path: Path) -> None:
    """Compose appends an untagged list; without this rule the tests above
    could stay green with ``!override`` gone.

    Neuter: replace ``ports.extend(layer)`` with an assignment -> RED.
    """
    files = [tmp_path / "base.yml", tmp_path / "overlay.yml"]
    for path, port in zip(files, ("443:443", "8443:443"), strict=True):
        path.write_text(
            f'services:\n  traefik:\n    ports: ["{port}"]\n', encoding="utf-8"
        )
    assert merged_ports(files, "traefik") == ["443:443", "8443:443"]


def test_every_localhost_url_in_the_job_uses_8443() -> None:
    """Neuter: put ``https://localhost/health`` back in the wait loop -> RED."""
    job = _job()
    text = yaml.safe_dump(job)
    ports = re.findall(r"https?://localhost(?::(\d+))?", text)
    assert ports and set(ports) == {"8443"}, ports
    wait = job["steps"][_step_index("/health")]["run"]
    assert f"{CI_BASE_URL}/health" in wait


def test_every_https_call_in_the_smoke_job_uses_8443() -> None:
    """Neuter: put any one call back on ``https://localhost/`` -> RED."""
    runs = "\n".join(str(s.get("run", "")) for s in _job("e2e")["steps"])
    ports = re.findall(r"https://localhost(?::(\d+))?", runs)
    # wait loop, /health, chat completion, /context, /metrics
    assert ports == ["8443"] * 5, ports
    assert "http://localhost:8080/api/overview" in runs


def test_smoke_job_overlay_changes_only_traefik_ports() -> None:
    """The ``e2e`` job keeps pulling its fixed published memory-server tag.

    Neuter: add ``build:`` to the overlay, or select the build overlay -> RED.
    """
    assert _ci_files("e2e") == [BASE_COMPOSE, SMOKE_OVERLAY]
    doc = load_compose(SMOKE_OVERLAY)
    assert set(doc) == {"services"} and set(doc["services"]) == {"traefik"}
    assert set(doc["services"]["traefik"]) == {"ports"}
    runs = "\n".join(str(s.get("run", "")) for s in _job("e2e")["steps"])
    assert re.search(r"^\s*AUDITTRACE_IMAGE_TAG=\d+\.\d+\.\d+$", runs, re.M)


@pytest.mark.parametrize("script", SMOKE_SCRIPTS)
def test_smoke_step_receives_the_8443_base_url(script: str) -> None:
    """Neuter: delete ``AUDITTRACE_BASE_URL`` from the job env -> RED."""
    job = _job()
    step = job["steps"][_step_index(f"tests/integration/compose/{script}")]
    env = {**job.get("env", {}), **step.get("env", {})}
    assert env.get("AUDITTRACE_BASE_URL") == CI_BASE_URL


@pytest.mark.parametrize("name", JOBS)
def test_port_diagnostic_runs_before_the_stack_comes_up(name: str) -> None:
    """Neuter: delete the step, or move it after the bring-up -> RED."""
    assert _step_index("ss -ltnp", name) < _step_index("docker compose up", name)


@pytest.mark.parametrize("name", JOBS)
@pytest.mark.parametrize(
    "fake_sudo",
    [
        pytest.param("#!/bin/sh\nexit 1\n", id="sudo-fails"),
        pytest.param('#!/bin/sh\necho "args: $*"\n', id="sudo-works"),
    ],
)
def test_port_diagnostic_never_fails_the_job(
    tmp_path: Path, fake_sudo: str, name: str
) -> None:
    """Runs the real step text the way Actions does (``bash -e``).

    Neuter: remove ``|| true`` -> the ``sudo-fails`` case is RED.
    """
    sudo = tmp_path / "sudo"
    sudo.write_text(fake_sudo, encoding="utf-8")
    sudo.chmod(0o755)
    script = _job(name)["steps"][_step_index("ss -ltnp", name)]["run"]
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
