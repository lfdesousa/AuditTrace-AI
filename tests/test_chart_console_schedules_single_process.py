"""F38(a): the console sets SCHEDULES_SINGLE_PROCESS only for exactly one replica.

Upstream refuses to arm its scheduler without Redis unless told the deployment
is one process; with several replicas the flag would be a lie, so it must
never render for ``replicaCount`` other than 1.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests._chart_cells import BASE_SET, CELLS, helm_template

CONSOLE = (*BASE_SET, *CELLS["c4-vault-console"])
FLAG = "SCHEDULES_SINGLE_PROCESS"


def _librechat_env(replicas: int | None) -> list[dict[str, Any]]:
    sets = CONSOLE
    if replicas is not None:
        sets = (*CONSOLE, f"console.librechat.replicaCount={replicas}")
    docs = helm_template(sets)
    deployments = [
        d
        for d in docs
        if d.get("kind") == "Deployment"
        and d["metadata"]["name"].endswith("-librechat")
    ]
    assert len(deployments) == 1
    containers = deployments[0]["spec"]["template"]["spec"]["containers"]
    (main,) = [c for c in containers if c["name"] == "librechat"]
    return main["env"]


def test_default_single_replica_sets_the_flag() -> None:
    env = _librechat_env(None)
    assert [e for e in env if e["name"] == FLAG] == [{"name": FLAG, "value": "true"}]


def test_explicit_one_replica_sets_the_flag() -> None:
    env = _librechat_env(1)
    assert {"name": FLAG, "value": "true"} in env


@pytest.mark.parametrize("replicas", [2, 3])
def test_more_than_one_replica_never_sets_the_flag(replicas: int) -> None:
    assert FLAG not in [e["name"] for e in _librechat_env(replicas)]
