"""B6 WEB-SEARCH-AUDITED S2 -- chart guards beyond ``test_chart_web_search*.py``.

Those files pin what an ENABLED render holds. This one pins what must NOT appear unless the
feature is on, and the two render refusals they do not name:

* the storage grant, the versioning step, the console's ``agents`` endpoint and the BFF's
  exchange audience are rendered only with ``webSearch.enabled``;
* ``webSearch.provider=api`` without Vault fails the render by name (the key is read from
  Vault, never from a value);
* a host that is an IP literal, carries a port or is upper case fails by name.

Neuters (each alone, then restored): render the storage grant unconditionally ->
``test_the_storage_grant_and_versioning_are_off_by_default`` RED; drop the Vault check in
``audittrace.webSearch.validate`` -> ``test_the_api_provider_needs_vault`` RED; loosen the
host pattern -> ``test_a_provider_host_must_be_a_lowercase_dns_name`` RED.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import render_cell
from tests.test_chart_web_search import API, SEARXNG, _docs, _one, _render


def test_the_storage_grant_and_versioning_are_off_by_default() -> None:
    job = _one(render_cell("c4-vault-console"), "Job", "audittrace-minio-bucket-init")
    script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    assert "policy/*" not in script and "version enable" not in script


def test_the_console_and_the_bff_carry_nothing_of_search_by_default() -> None:
    docs = render_cell("c4-vault-console")
    config = _one(docs, "ConfigMap", "audittrace-librechat-yaml")
    librechat = yaml.safe_load(config["data"]["librechat.yaml"])
    assert "interface" not in librechat and "agents" not in librechat["endpoints"]
    for workload in ("audittrace-librechat", "audittrace-librechat-bff"):
        spec = _one(docs, "Deployment", workload)["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value") for c in spec["containers"] for e in c["env"]}
        assert env.get("ENDPOINTS", "custom") == "custom"
        assert not [n for n in env if "WEB_SEARCH" in n], workload


def test_the_api_provider_needs_vault(tmp_path: Path) -> None:
    proc = _render(tmp_path, API)
    assert proc.returncode != 0
    assert "webSearch.provider=api needs vault.enabled=true" in proc.stderr


def test_the_api_provider_renders_with_vault(tmp_path: Path) -> None:
    docs = _docs(_render(tmp_path, API, "vault.enabled=true"))
    memory = _one(docs, "Deployment", "audittrace-memory-server")["spec"]["template"]
    template = memory["metadata"]["annotations"][
        "vault.hashicorp.com/agent-inject-template-env"
    ]
    assert 'secret "kv/data/audittrace/web_search/api"' in template
    assert "AUDITTRACE_WEB_SEARCH_API_URL=" in template


@pytest.mark.parametrize(
    "host",
    ["10.0.0.1", "example.org:8443", "Example.Org", "localhost", "a_b.example.org"],
)
def test_a_provider_host_must_be_a_lowercase_dns_name(
    tmp_path: Path, host: str
) -> None:
    values: dict[str, Any] = {
        "webSearch": {
            "enabled": True,
            "provider": "searxng",
            "searxng": {
                "enabled": True,
                "engineHosts": [host],
                "engines": [{"name": "duckduckgo", "hosts": [host]}],
            },
        }
    }
    proc = _render(tmp_path, values, "vault.enabled=true")
    assert proc.returncode != 0
    assert "webSearch.searxng.engineHosts" in proc.stderr


def test_the_provider_service_entries_follow_the_mesh_switch(tmp_path: Path) -> None:
    docs = _docs(
        _render(tmp_path, SEARXNG, "vault.enabled=true", "istio.enabled=false")
    )
    kinds = {d["kind"] for d in docs}
    assert not kinds & {"ServiceEntry", "Sidecar"}
    assert "Deployment" in kinds and "NetworkPolicy" in kinds
    pod = _one(docs, "Deployment", "audittrace-web-fetcher")["spec"]["template"]
    assert pod["metadata"]["annotations"]["sidecar.istio.io/inject"] == "false"


def test_a_value_file_cannot_smuggle_a_stale_key(tmp_path: Path) -> None:
    path = tmp_path / "stale.yaml"
    path.write_text(json.dumps({"webSearch": {"fetchHosts": ["a.example.org"]}}))
    from tests._chart_cells import BASE_SET, helm_run

    proc = helm_run(BASE_SET, files=(path,))
    assert proc.returncode != 0
    assert "webSearch.fetchHosts" in proc.stderr
    assert re.search(r"read-policy file", proc.stderr)


def test_the_fetcher_holds_no_token_and_cannot_write_its_root(
    tmp_path: Path,
) -> None:
    """F4: the one workload that reads hostile internet content needs no Kubernetes API and
    writes nothing it does not own. Neuters (each alone, restored): drop
    ``automountServiceAccountToken: false`` from the pod or from the ServiceAccount, or set
    ``readOnlyRootFilesystem: false`` -> RED."""
    docs = _docs(_render(tmp_path, SEARXNG, "vault.enabled=true"))
    pod = _one(docs, "Deployment", "audittrace-web-fetcher")["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert (
        _one(docs, "ServiceAccount", "audittrace-web-fetcher")[
            "automountServiceAccountToken"
        ]
        is False
    )
    (container,) = pod["containers"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    volumes = {v["name"]: v for v in pod["volumes"]}
    for mount in container["volumeMounts"]:
        assert "emptyDir" in volumes[mount["name"]], mount


def test_the_searxng_secret_keeps_an_existing_key_across_upgrades() -> None:
    """A1: ``helm template`` cannot answer ``lookup`` (it returns an empty map offline), so the
    keep-the-key branch cannot be rendered here; the template text is pinned instead. A render
    that regenerated the key on every upgrade would invalidate SearXNG's signed cookies at each
    rollout. Neuters: drop the lookup, or the branch that reads the existing key -> RED."""
    text = (
        Path(__file__).resolve().parents[1]
        / "charts/audittrace/templates/web-search/secret-searxng.yaml"
    ).read_text(encoding="utf-8")
    assert 'lookup "v1" "Secret" .Release.Namespace' in text
    assert 'hasKey $existing.data "secret-key"' in text
    assert 'index $existing.data "secret-key" | b64dec' in text
    # the fresh key is the fallback only, never the first branch
    assert text.index("b64dec") < text.index("randAlphaNum")
