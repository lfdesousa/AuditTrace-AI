"""I3 WU-C4: the chart values of the runtime model catalogue (ADDENDUM-2 section 8,
ADDENDUM-3 section 3).

``test_defaults_render_byte_identical`` pins what the defaults must NOT render (no
catalogue env, ``fetch: false``, no ``policy/`` grant, no ``BAN_`` variable); byte identity
with the previous chart is measured in the build record, not by this test.
"""

from __future__ import annotations

import fnmatch
import functools
import json
import re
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


SHARED = "memory-shared"
GET, PUT = "s3:GetObject", "s3:PutObject"
CATALOGUE_OBJECT = "policy/models/catalogue.json"
SOURCES_OBJECT = "policy/image-sources/sources.json"
WEB_SEARCH_ON = (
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
)


def _allowed(extra: tuple[str, ...], who: str, action: str, key: str) -> bool:
    """What the RENDERED MinIO policy of ``who`` answers for one object action."""
    (job,) = [
        d
        for d in _docs(*extra)
        if d["kind"] == "Job" and d["metadata"]["name"].endswith("minio-bucket-init")
    ]
    script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    found = re.search(
        rf"cat >/tmp/{who}\.json <<JSON\n(.*?)\n[ \t]*JSON\n", script, re.S
    )
    assert found, f"no {who} policy in the rendered bucket-init Job"
    policy = json.loads(
        found.group(1)
        .replace("${SHARED_BUCKET}", SHARED)
        .replace("${PRIVATE_BUCKET}", "p")
    )
    effects = set()
    for statement in policy["Statement"]:
        if any(fnmatch.fnmatchcase(action, a) for a in statement["Action"]) and any(
            fnmatch.fnmatchcase(f"arn:aws:s3:::{SHARED}/{key}", r)
            for r in statement["Resource"]
        ):
            effects.add(statement["Effect"])
    return effects == {"Allow"}


@pytest.mark.parametrize(
    ("action", "key", "expected"),
    [
        (GET, CATALOGUE_OBJECT, True),
        (PUT, CATALOGUE_OBJECT, True),
        (GET, SOURCES_OBJECT, True),
        (PUT, SOURCES_OBJECT, False),
        (PUT, "policy/web-search/policy.json", False),
        (PUT, "policy/anything-else.json", False),
    ],
)
def test_the_catalogue_switch_grants_the_catalogue_prefix_only(
    action: str, key: str, expected: bool
) -> None:
    assert _allowed(CATALOGUE_ON, "audittrace_app", action, key) is expected


def test_without_the_catalogue_the_server_cannot_touch_the_catalogue_object() -> None:
    assert _allowed((), "audittrace_app", PUT, CATALOGUE_OBJECT) is False
    assert _allowed((), "audittrace_app", GET, CATALOGUE_OBJECT) is False


@pytest.mark.parametrize("extra", [WEB_SEARCH_ON, (*WEB_SEARCH_ON, *CATALOGUE_ON)])
def test_web_search_keeps_its_own_grant_on_the_whole_policy_prefix(
    extra: tuple[str, ...],
) -> None:
    assert _allowed(extra, "audittrace_app", PUT, "policy/web-search/policy.json")
    assert _allowed(extra, "audittrace_app", PUT, CATALOGUE_OBJECT)


def test_content_control_reads_no_catalogue_object() -> None:
    assert _allowed(CATALOGUE_ON, "content_control", GET, CATALOGUE_OBJECT) is False


def test_the_external_store_refusal_names_the_catalogue_prefix() -> None:
    result = _template(*CATALOGUE_ON, *_EXTERNAL_STORE)
    assert "GET and PUT on policy/models/*" in result.stderr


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
    assert job.count("/policy/models/*") == 1  # the app grant
    assert job.count("/policy/*") == 1  # the content_control deny
    assert "mc version enable" in job


_EXTERNAL_STORE = (
    "--set",
    "objectStorage.backend=aws",
    "--set",
    "objectStorage.aws.bucket=b",
    "--set",
    "objectStorage.aws.region=eu-central-2",
    "--set",
    "objectStorage.aws.privateBucket=p",
)


def _refused(named: str, *args: str) -> None:
    result = _template(*args)
    assert result.returncode != 0
    assert named in result.stderr


def test_fetch_without_catalogue_fails_render() -> None:
    _refused(
        "memoryServer.modelCatalogue.enabled",
        "--set",
        "console.librechat.modelsFetch=true",
    )


def test_catalogue_without_seed_fails_render() -> None:
    _refused(
        "memoryServer.modelCatalogue.seed",
        "--set",
        "memoryServer.modelCatalogue.enabled=true",
    )


def test_catalogue_external_store_without_ack_fails_render() -> None:
    _refused(
        "memoryServer.modelCatalogue.policyPrefixGranted",
        *CATALOGUE_ON,
        *_EXTERNAL_STORE,
    )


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
    result = _template(*CATALOGUE_ON, *_EXTERNAL_STORE, *extra)
    assert result.returncode == 0, result.stderr
