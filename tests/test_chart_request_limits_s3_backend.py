"""IR-1: the request limits on the ``aws`` backend (any S3-compatible store).

MinIO is the laptop's store only (operator, 2026-12-30). On the ``aws`` backend the chart
grants nothing on the store: the permissions come from the store's own role or credential.
What the chart must still do there is tell the memory server who may read the limits in
force, keep that path off the gateway, and assume no MinIO.
Read from ``helm template`` output, never from template text.
"""

from __future__ import annotations

from functools import cache

import pytest

from tests._chart_cells import BASE_SET, CELLS, helm_template

S3_SET = (
    "objectStorage.backend=aws",
    "objectStorage.aws.region=test-region",
    "objectStorage.aws.bucket=test-shared",
    "objectStorage.aws.privateBucket=test-private",
    "objectStorage.aws.endpointUrl=https://s3.test.invalid",
)
EFFECTIVE = "/system/request-limits/effective"
CONSOLE_CELL = "c4-vault-console"


@cache
def _docs(cell: str) -> tuple[dict, ...]:
    return tuple(helm_template((*BASE_SET, *CELLS[cell], *S3_SET)))


def _memory_env(cell: str) -> dict[str, str]:
    (deployment,) = [
        d
        for d in _docs(cell)
        if d.get("kind") == "Deployment"
        and d["metadata"]["name"].endswith("memory-server")
    ]
    containers = deployment["spec"]["template"]["spec"]["containers"]
    (server,) = [c for c in containers if c["name"] == "memory-server"]
    return {e["name"]: str(e.get("value", "")) for e in server["env"]}


@pytest.mark.parametrize("cell", sorted(CELLS))
def test_the_s3_backend_renders_no_bucket_init_job(cell: str) -> None:
    jobs = [d["metadata"]["name"] for d in _docs(cell) if d.get("kind") == "Job"]
    assert not [name for name in jobs if "bucket-init" in name]


@pytest.mark.parametrize("cell", sorted(CELLS))
def test_the_memory_server_is_given_the_s3_backend_and_no_minio(cell: str) -> None:
    env = _memory_env(cell)
    assert env["AUDITTRACE_OBJECT_STORAGE_BACKEND"] == "aws"
    assert not [name for name in env if "MINIO" in name]


def test_the_limits_reader_is_named_on_the_s3_backend() -> None:
    env = _memory_env(CONSOLE_CELL)
    assert env["AUDITTRACE_REQUEST_LIMITS_READER"].startswith("spiffe://cluster.local/")


def test_the_effective_path_is_kept_off_the_gateway_on_the_s3_backend() -> None:
    operations = [
        op["operation"]
        for d in _docs(CONSOLE_CELL)
        if d.get("kind") == "AuthorizationPolicy"
        for rule in d["spec"].get("rules", [])
        for op in rule.get("to", [])
    ]
    admitting = [o for o in operations if EFFECTIVE in o.get("paths", [])]
    assert [o["methods"] for o in admitting] == [["GET"]]
    assert [o for o in operations if EFFECTIVE in o.get("notPaths", [])]
