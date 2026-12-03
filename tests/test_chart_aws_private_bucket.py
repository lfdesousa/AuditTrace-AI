"""The AWS object-storage backend renders the private bucket, or the render fails.

The memory server refuses to start with ``objectStorage.backend=aws`` when
``AUDITTRACE_AWS_PRIVATE_BUCKET`` is empty (ADR-062 tier separation: the
private tier has its own bucket). The chart rendered the shared bucket,
region, endpoint and credentials for that backend but never the private
bucket, so every S3 install crash-looped at start.

Contract: ``objectStorage.aws.privateBucket`` is rendered as
``AUDITTRACE_AWS_PRIVATE_BUCKET``; with backend=aws an empty value, or a value
equal to ``objectStorage.aws.bucket``, fails the render with a message that
names the key (fail closed). The default (minio) render carries no such env.
"""

from __future__ import annotations

import pytest

from tests._chart_cells import BASE_SET, helm_run, helm_template

AWS = (
    *BASE_SET,
    "vault.enabled=false",
    "objectStorage.backend=aws",
    "objectStorage.aws.region=region-a",
    "objectStorage.aws.bucket=bucket-shared-a",
)


def _memory_env(sets: tuple[str, ...]) -> dict[str, str]:
    for doc in helm_template(sets):
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == (
            "audittrace-memory-server"
        ):
            container = doc["spec"]["template"]["spec"]["containers"][0]
            return {e["name"]: e.get("value", "") for e in container["env"]}
    raise AssertionError("memory-server Deployment not rendered")


def test_aws_render_carries_the_private_bucket() -> None:
    env = _memory_env((*AWS, "objectStorage.aws.privateBucket=bucket-private-a"))
    assert env["AUDITTRACE_AWS_PRIVATE_BUCKET"] == "bucket-private-a"
    assert env["AUDITTRACE_AWS_BUCKET"] == "bucket-shared-a"


def test_aws_render_without_a_private_bucket_fails_closed() -> None:
    proc = helm_run(AWS)
    assert proc.returncode != 0
    assert "objectStorage.aws.privateBucket is empty" in proc.stderr


def test_aws_render_with_the_private_bucket_equal_to_the_shared_one_fails() -> None:
    proc = helm_run((*AWS, "objectStorage.aws.privateBucket=bucket-shared-a"))
    assert proc.returncode != 0
    assert "must differ from objectStorage.aws.bucket" in proc.stderr


@pytest.mark.parametrize("backend_sets", [(), ("objectStorage.backend=minio",)])
def test_the_default_minio_render_has_no_aws_private_bucket_env(
    backend_sets: tuple[str, ...],
) -> None:
    env = _memory_env((*BASE_SET, "vault.enabled=false", *backend_sets))
    assert "AUDITTRACE_AWS_PRIVATE_BUCKET" not in env
    assert env["AUDITTRACE_OBJECT_STORAGE_BACKEND"] == "minio"
