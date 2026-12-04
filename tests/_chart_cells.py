"""Shared helm-render helper: the five chart-test cells plus the preflight set.

The cells mirror the CI ``helm-lint`` placeholder set (``--set`` values that are
never real secrets) and the five-cell grid the harness renders (c0 .. c4). The
preflight set is the placeholder set ``scripts/deploy-preflight.sh`` renders
with when it is given no values file. Renders are cached per process.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

import yaml

CHART_DIR = Path(__file__).resolve().parent.parent / "charts" / "audittrace"
RELEASE = "audittrace"
NAMESPACE = "audittrace"

BASE_SET: tuple[str, ...] = (
    "secrets.minio.secretKey=ci-test",
    "secrets.minio.kmsKey=ci-test",
    "secrets.chromadb.token=ci-test",
    "secrets.keycloak.adminPassword=ci-test",
    "secrets.postgres.appPassword=ci-test",
    "secrets.postgres.password=ci-test",
    "secrets.redis.password=ci-test",
    "secrets.summariser.password=ci-test",
    "externalLLM.host=llm.test.invalid",
    "observability.external.langfuseHost=langfuse.test.invalid",
    "observability.external.tempoHost=tempo.test.invalid",
    "observability.external.lokiHost=loki.test.invalid",
)

CELLS: dict[str, tuple[str, ...]] = {
    "c0-defaults": ("vault.enabled=false",),
    "c1-vault": ("vault.enabled=true",),
    "c2-vault-nopg": ("vault.enabled=true", "postgresql.enabled=false"),
    "c3-vault-nomanagerole": (
        "vault.enabled=true",
        "memoryServer.summariser.manageRole=false",
    ),
    "c4-vault-console": ("vault.enabled=true", "console.enabled=true"),
}

#: ``scripts/deploy-preflight.sh`` with no values file: its own placeholders.
PREFLIGHT_SET: tuple[str, ...] = (
    "vault.enabled=true",
    "secrets.minio.secretKey=preflight",
    "secrets.minio.kmsKey=preflight",
    "secrets.chromadb.token=preflight",
    "secrets.keycloak.adminPassword=preflight",
    "secrets.postgres.appPassword=preflight",
    "secrets.postgres.password=preflight",
    "secrets.redis.password=preflight",
    "secrets.summariser.password=preflight",
    "externalLLM.host=preflight.invalid",
    "observability.external.langfuseHost=preflight.invalid",
    "observability.external.tempoHost=preflight.invalid",
    "observability.external.lokiHost=preflight.invalid",
    "memoryServer.image.tag=latest",
)

ALL_CELLS: tuple[str, ...] = (*CELLS, "preflight-placeholder")


def helm_run(
    sets: tuple[str, ...], *, files: tuple[Path, ...] = (), namespace: str = NAMESPACE
) -> subprocess.CompletedProcess[str]:
    """Run ``helm template`` and return the process (no exception on a refusal)."""
    helm = shutil.which("helm")
    if helm is None:
        raise AssertionError("helm is required on PATH for the chart tests")
    argv = [helm, "template", RELEASE, str(CHART_DIR), "-n", namespace]
    for f in files:
        argv += ["-f", str(f)]
    for item in sets:
        argv += ["--set", item]
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def helm_template(
    sets: tuple[str, ...], *, files: tuple[Path, ...] = (), namespace: str = NAMESPACE
) -> tuple[dict[str, Any], ...]:
    """Render the chart with ``--set`` values (and values files); fail closed."""
    proc = helm_run(sets, files=files, namespace=namespace)
    if proc.returncode != 0:
        raise AssertionError(f"helm template failed: {proc.stderr[-600:]}")
    return tuple(d for d in yaml.safe_load_all(proc.stdout) if d)


@cache
def render_cell(cell: str) -> tuple[dict[str, Any], ...]:
    if cell == "preflight-placeholder":
        return helm_template(PREFLIGHT_SET)
    return helm_template((*BASE_SET, *CELLS[cell]))


def objects(cell: str, kind: str) -> Iterator[dict[str, Any]]:
    for doc in render_cell(cell):
        if doc.get("kind") == kind:
            yield doc
