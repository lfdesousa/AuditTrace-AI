"""I3 WU-C4: the chart values of the runtime model catalogue (ADDENDUM-2 section 8,
ADDENDUM-3 section 3).

``test_defaults_render_byte_identical`` pins what the defaults must NOT render (no
catalogue env, ``fetch: false``, no ``policy/`` grant, no ``BAN_`` variable); byte identity
with the previous chart is measured in the build record, not by this test.
"""

from __future__ import annotations

import functools
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from tests.test_console_k3s_guards import (
    _LINT_SECRETS,
    CHART_DIR,
    NAMESPACE,
    RELEASE,
    _librechat_yaml_configmap_doc,
)

CATALOGUE_ON = (
    "--set",
    "memoryServer.modelCatalogue.enabled=true",
    "--set-json",
    'memoryServer.modelCatalogue.seed=["qwen","apertus"]',
)


@functools.lru_cache
def _template(*extra: str) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    assert helm is not None, "helm CLI not on PATH: the chart render tests need it"
    return subprocess.run(
        [
            helm,
            "template",
            RELEASE,
            str(CHART_DIR),
            "-n",
            NAMESPACE,
            "--set",
            "console.enabled=true",
            *_LINT_SECRETS,
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _docs(*extra: str) -> list[dict[str, Any]]:
    result = _template(*extra)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def _env_of_memory_server(docs: list[dict[str, Any]]) -> dict[str, str]:
    (deployment,) = [
        d
        for d in docs
        if d["kind"] == "Deployment"
        and d["metadata"]["name"] == f"{RELEASE}-memory-server"
    ]
    containers = deployment["spec"]["template"]["spec"]["containers"]
    (server,) = [c for c in containers if c["name"] == "memory-server"]
    return {e["name"]: e.get("value", "") for e in server["env"]}


def _endpoint(docs: list[dict[str, Any]]) -> dict[str, Any]:
    endpoint: dict[str, Any] = _librechat_yaml_configmap_doc(docs)["endpoints"][
        "custom"
    ][0]
    return endpoint


def _bucket_job(docs: list[dict[str, Any]]) -> str:
    (job,) = [
        d
        for d in docs
        if d["kind"] == "Job" and d["metadata"]["name"].endswith("minio-bucket-init")
    ]
    return str(job["spec"]["template"]["spec"]["containers"][0]["command"])


def test_defaults_render_byte_identical() -> None:
    docs = _docs()
    env = _env_of_memory_server(docs)
    assert [n for n in env if "MODEL_CATALOGUE" in n] == []
    assert _endpoint(docs)["models"]["fetch"] is False
    assert "/policy/*" not in _bucket_job(docs)
    assert "BAN_" not in _template().stdout


def test_catalogue_values_render_env_and_fetch_true() -> None:
    docs = _docs(*CATALOGUE_ON, "--set", "console.librechat.modelsFetch=true")
    env = _env_of_memory_server(docs)
    assert env["AUDITTRACE_MODEL_CATALOGUE_ENABLED"] == "true"
    assert env["AUDITTRACE_MODEL_CATALOGUE_SEED"] == '["qwen","apertus"]'
    assert _endpoint(docs)["models"]["fetch"] is True
    assert "BAN_" not in _template(*CATALOGUE_ON).stdout


def test_catalogue_only_renders_policy_grant_and_deny() -> None:
    job = _bucket_job(_docs(*CATALOGUE_ON))
    assert job.count("/policy/*") == 2  # the app grant and the content_control deny
    assert "mc version enable" in job


@pytest.mark.parametrize(
    ("args", "named"),
    [
        (
            ("--set", "console.librechat.modelsFetch=true"),
            "memoryServer.modelCatalogue.enabled",
        ),
        (
            ("--set", "memoryServer.modelCatalogue.enabled=true"),
            "memoryServer.modelCatalogue.seed",
        ),
        (
            (
                *CATALOGUE_ON,
                "--set",
                "objectStorage.backend=aws",
                "--set",
                "objectStorage.aws.bucket=b",
                "--set",
                "objectStorage.aws.region=eu-central-2",
                "--set",
                "objectStorage.aws.privateBucket=p",
            ),
            "memoryServer.modelCatalogue.policyPrefixGranted",
        ),
    ],
    ids=["fetch-without-catalogue", "catalogue-without-seed", "external-without-ack"],
)
def test_contradictory_values_fail_the_render(
    args: tuple[str, ...], named: str
) -> None:
    result = _template(*args)
    assert result.returncode != 0
    assert named in result.stderr


@pytest.mark.parametrize(
    "extra",
    [
        ("--set", "memoryServer.modelCatalogue.policyPrefixGranted=true"),
        (
            "--set",
            "webSearch.enabled=true",
            "--set",
            "webSearch.provider=searxng",
            "--set",
            "webSearch.searxng.enabled=true",
            "--set-json",
            'webSearch.searxng.engineHosts=["duckduckgo.com"]',
            "--set-json",
            'webSearch.searxng.engines=[{"name":"duckduckgo","hosts":["duckduckgo.com"]}]',
            "--set",
            "vault.enabled=true",
        ),
    ],
    ids=["acknowledged", "web-search-on"],
)
def test_an_external_store_with_the_grant_renders(extra: tuple[str, ...]) -> None:
    aws = (
        "--set",
        "objectStorage.backend=aws",
        "--set",
        "objectStorage.aws.bucket=b",
        "--set",
        "objectStorage.aws.region=eu-central-2",
        "--set",
        "objectStorage.aws.privateBucket=p",
    )
    result = _template(*CATALOGUE_ON, *aws, *extra)
    assert result.returncode == 0, result.stderr
