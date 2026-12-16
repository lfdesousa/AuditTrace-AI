"""B6 WEB-SEARCH-AUDITED ADDENDUM-1 -- the chart (AC-14 rewritten; RED at base).

The read policy is a file in object storage, so the chart holds NO host list: no
``fetchHosts`` value, no per-host ServiceEntry for pages. What the chart installs ONCE is
the fetcher: its own Deployment and service account, callable by the memory server only,
whose sidecar alone passes unknown destinations (original destination, so the address the
application validated is the address dialled), behind a NetworkPolicy that is the
egress-side address control. Provider hosts (SearXNG engines, the paid API) stay
per-host ServiceEntries.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, NAMESPACE, helm_run, render_cell

CHART = Path(__file__).resolve().parents[1] / "charts/audittrace"
FETCHER = "audittrace-web-fetcher"
SEARXNG: dict[str, Any] = {
    "webSearch": {
        "enabled": True,
        "provider": "searxng",
        "searxng": {
            "enabled": True,
            "engineHosts": ["duckduckgo.com", "www.startpage.com"],
            "engines": [
                {"name": "duckduckgo", "hosts": ["duckduckgo.com"]},
                {"name": "startpage", "hosts": ["www.startpage.com"]},
            ],
        },
    }
}
API: dict[str, Any] = {
    "webSearch": {
        "enabled": True,
        "provider": "api",
        "api": {"host": "api.search.example.invalid"},
    }
}
# Every address the application rule refuses (spec 5.2 and ADDENDUM-1 S2) must also be
# refused by the NetworkPolicy; the two public controls must pass on TCP 443 only.
REFUSED = [
    "10.0.0.1", "10.42.0.7", "10.43.0.1", "172.16.0.1", "192.168.1.231", "127.0.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "255.255.255.255", "192.0.2.1", "198.18.0.1", "::1", "fe80::1", "fd00:ec2::254", "fc00::1", "::ffff:127.0.0.1",
    "::ffff:10.0.0.1", "64:ff9b::a00:1", "2002:a00:1::1", "2001:db8::1", "ff02::1", "::", "::a00:1", "::ffff:0:a00:1", "64:ff9b:1::a00:1",
]  # fmt: skip
PUBLIC = ["93.184.216.34", "1.1.1.1"]


def _render(tmp_path: Path, values: dict[str, Any], *sets: str) -> Any:
    path = tmp_path / "web-search-values.yaml"
    path.write_text(json.dumps(values))
    return helm_run((*BASE_SET, *sets), files=(path,))


def _docs(proc: Any) -> list[dict[str, Any]]:
    assert proc.returncode == 0, proc.stderr
    return [d for d in yaml.safe_load_all(proc.stdout) if d]


@pytest.fixture
def docs(tmp_path: Path) -> list[dict[str, Any]]:
    return _docs(
        _render(tmp_path, SEARXNG, "vault.enabled=true", "console.enabled=true")
    )


def _one(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    found = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, (
        kind,
        name,
        [d["metadata"]["name"] for d in docs if d["kind"] == kind],
    )
    return found[0]


def _env(docs: list[dict[str, Any]], workload: str) -> dict[str, Any]:
    spec = _one(docs, "Deployment", workload)["spec"]["template"]["spec"]
    return {e["name"]: e for c in spec["containers"] for e in c.get("env", [])}


def test_default_renders_nothing_of_web_search() -> None:
    rendered = render_cell("c4-vault-console")
    text = json.dumps(rendered)
    assert (
        "WEB_SEARCH" not in text
        and "searxng" not in text.lower()
        and "web-fetcher" not in text
    )
    assert not [d for d in rendered if d["kind"] == "Sidecar"]
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert (
        values["webSearch"]["enabled"] is False
        and values["webSearch"]["provider"] == ""
    )
    assert "fetchHosts" not in values["webSearch"]


def test_the_host_list_is_not_a_chart_value(
    tmp_path: Path, docs: list[dict[str, Any]]
) -> None:
    env = _env(docs, "audittrace-memory-server")
    assert env["AUDITTRACE_WEB_SEARCH_PROVIDER"]["value"] == "searxng"
    assert env["AUDITTRACE_WEB_SEARCH_FETCHER_URL"]["value"] == f"http://{FETCHER}:8770"
    assert not [
        n for n in env if "FETCH_HOSTS" in n or "ALLOW_HTTP" in n or "READ_POLICY" in n
    ]
    stale = {
        "webSearch": {**SEARXNG["webSearch"], "fetchHosts": ["www.myswitzerland.com"]}
    }
    proc = _render(tmp_path, stale, "vault.enabled=true")
    assert proc.returncode != 0 and "webSearch.fetchHosts" in proc.stderr


def test_only_provider_hosts_get_a_service_entry_and_none_is_a_wildcard(
    docs: list[dict[str, Any]],
) -> None:
    entries = [d["spec"] for d in docs if d["kind"] == "ServiceEntry"]
    assert sorted(h for spec in entries for h in spec["hosts"]) == [
        "duckduckgo.com",
        "www.startpage.com",
    ]
    assert all(
        len(s["hosts"]) == 1
        and s["exportTo"] == ["."]
        and s["ports"] == [{"number": 443, "name": "https", "protocol": "TLS"}]
        for s in entries
    )
    assert [d["metadata"]["name"] for d in docs if d["kind"] == "Gateway"] == [
        "audittrace-gateway"
    ]
    assert not [
        d for d in docs if d["kind"] == "EnvoyFilter" and "web" in d["metadata"]["name"]
    ]


def test_the_fetcher_is_its_own_workload_and_identity_and_holds_no_secret(
    docs: list[dict[str, Any]],
) -> None:
    pod = _one(docs, "Deployment", FETCHER)["spec"]["template"]
    assert pod["spec"]["serviceAccountName"] == FETCHER
    _one(docs, "ServiceAccount", FETCHER)
    assert (
        pod["spec"]["serviceAccountName"]
        != _one(docs, "Deployment", "audittrace-memory-server")["spec"]["template"][
            "spec"
        ]["serviceAccountName"]
    )
    assert pod["metadata"]["labels"]["app.kubernetes.io/component"] == "web-fetcher"
    annotations = pod["metadata"].get("annotations", {})
    assert annotations.get("sidecar.istio.io/inject") == "true"
    assert not [
        a
        for a in annotations
        if a.partition("/")[0] == "vault.hashicorp.com" or "excludeOutbound" in a
    ]
    (container,) = pod["spec"]["containers"]
    assert container["command"] == [
        "uvicorn",
        "audittrace.web_fetcher:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8770",
    ]
    assert (
        container["image"]
        == _one(docs, "Deployment", "audittrace-memory-server")["spec"]["template"][
            "spec"
        ]["containers"][0]["image"]
    )
    assert not [
        e for e in container.get("env", []) if "valueFrom" in e
    ] and not container.get("envFrom")
    names = {e["name"] for e in container.get("env", [])}
    assert not [
        n
        for n in names
        if any(
            word in n
            for word in (
                "POSTGRES",
                "MINIO",
                "REDIS",
                "KEYCLOAK",
                "VAULT",
                "API_KEY",
                "S3",
            )
        )
    ], names


def test_only_the_memory_server_may_call_the_fetcher(
    docs: list[dict[str, Any]],
) -> None:
    policy = _one(docs, "AuthorizationPolicy", "audittrace-allow-web-fetcher")["spec"]
    assert (
        policy["selector"]["matchLabels"]["app.kubernetes.io/component"]
        == "web-fetcher"
    )
    assert policy.get("action", "ALLOW") == "ALLOW"
    principals = [
        p
        for rule in policy["rules"]
        for source in rule["from"]
        for p in source["source"]["principals"]
    ]
    assert principals == [f"cluster.local/ns/{NAMESPACE}/sa/memory-server"]
    assert all(rule.get("from") for rule in policy["rules"]), (
        "a rule without a source admits everyone"
    )


def test_only_the_fetchers_sidecar_passes_unknown_destinations(
    docs: list[dict[str, Any]],
) -> None:
    # Round 2: the in-cluster SearXNG has its own Sidecar, REGISTRY_ONLY (it refuses every
    # unregistered name; pinned in tests/test_chart_web_search_searxng.py). The invariant here
    # is that only the fetcher's Sidecar passes unknown destinations.
    sidecars = [
        d
        for d in docs
        if d["kind"] == "Sidecar"
        and d["spec"]["outboundTrafficPolicy"]["mode"] != "REGISTRY_ONLY"
    ]
    assert [d["metadata"]["name"] for d in sidecars] == [FETCHER]
    spec = sidecars[0]["spec"]
    labels = _one(docs, "Deployment", FETCHER)["spec"]["template"]["metadata"]["labels"]
    selector = spec["workloadSelector"]["labels"]
    assert selector and selector.items() <= labels.items(), (
        "a Sidecar without a workload selector opens the whole namespace"
    )
    assert selector["app.kubernetes.io/component"] == "web-fetcher"
    assert spec["outboundTrafficPolicy"] == {"mode": "ALLOW_ANY"}
    for workload in (
        "audittrace-memory-server",
        "audittrace-librechat",
        "audittrace-librechat-bff",
    ):
        other = _one(docs, "Deployment", workload)["spec"]["template"]["metadata"][
            "labels"
        ]
        assert not selector.items() <= other.items(), workload


def test_the_memory_server_itself_gets_no_open_egress(
    docs: list[dict[str, Any]],
) -> None:
    annotations = _one(docs, "Deployment", "audittrace-memory-server")["spec"][
        "template"
    ]["metadata"].get("annotations", {})
    assert not [
        a for a in annotations if "excludeOutbound" in a or "includeOutbound" in a
    ]


def test_the_storage_grant_lets_the_server_read_and_write_the_policy_prefix_and_nobody_delete_it(
    docs: list[dict[str, Any]],
) -> None:
    job = _one(docs, "Job", "audittrace-minio-bucket-init")
    script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]

    def statements(name: str) -> list[dict[str, Any]]:
        body = re.search(rf"cat >/tmp/{name}\.json <<JSON\n(.*?)\nJSON\n", script, re.S)
        assert body, name
        text = (
            body.group(1)
            .replace("${SHARED_BUCKET}", "memory-shared")
            .replace("${PRIVATE_BUCKET}", "memory-private")
        )
        return list(json.loads(text)["Statement"])

    def actions(name: str, effect: str) -> set[str]:
        return {
            a
            for s in statements(name)
            if s["Effect"] == effect
            and "arn:aws:s3:::memory-shared/policy/*" in s["Resource"]
            for a in s["Action"]
        }

    assert actions("audittrace_app", "Allow") == {"s3:GetObject", "s3:PutObject"}
    assert "s3:GetObject" in actions("content_control", "Deny") and not actions(
        "content_control", "Allow"
    )
    assert (
        "mc version enable" in script
        and "${SHARED_BUCKET}"
        in script.split("mc version enable", 1)[1].splitlines()[0]
    )


def test_the_limiter_command_is_in_the_memory_servers_redis_acl() -> None:
    for name in ("values-redis-acl.yaml", "values-redis-acl-monitoring.yaml"):
        (line,) = [
            ln
            for ln in (CHART / name).read_text().splitlines()
            if ln.strip().startswith("user memory-server ")
        ]
        assert " ~audittrace:* " in line and " +incr " in f"{line} ", name
        assert "+@all" not in line and "+eval" not in line and "+multi" not in line, (
            name
        )


def test_the_api_key_comes_from_vault_and_is_never_a_value(tmp_path: Path) -> None:
    proc = _render(tmp_path, API, "vault.enabled=true")
    docs = _docs(proc)
    env = _env(docs, "audittrace-memory-server")
    assert env["AUDITTRACE_WEB_SEARCH_PROVIDER"]["value"] == "api"
    assert (
        "AUDITTRACE_WEB_SEARCH_API_KEY" not in env
        and "AUDITTRACE_WEB_SEARCH_API_URL" not in env
    )
    policies = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("vault-policies")
    )
    assert "/web_search/api" in policies["data"]["audittrace-server.hcl"]
    assert sorted(
        h for e in docs if e["kind"] == "ServiceEntry" for h in e["spec"]["hosts"]
    ) == ["api.search.example.invalid"]
    assert not [
        d
        for d in docs
        if d["kind"] == "Deployment" and "searxng" in d["metadata"]["name"]
    ]
    _one(docs, "Deployment", FETCHER)


def test_bad_values_fail_the_render_by_name(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        ({"webSearch": {"enabled": True, "provider": ""}}, "webSearch.provider"),
        ({"webSearch": {"enabled": True, "provider": "bing"}}, "webSearch.provider"),
        (
            {
                "webSearch": {
                    "enabled": True,
                    "provider": "searxng",
                    "searxng": {
                        "enabled": True,
                        "engineHosts": [],
                        "engines": [
                            {"name": "duckduckgo", "hosts": ["duckduckgo.com"]}
                        ],
                    },
                }
            },
            "webSearch.searxng.engineHosts",
        ),
        (
            {
                "webSearch": {
                    "enabled": True,
                    "provider": "searxng",
                    "searxng": {
                        "enabled": True,
                        "engineHosts": ["*.example.org"],
                        "engines": [{"name": "duckduckgo", "hosts": ["*.example.org"]}],
                    },
                }
            },
            "webSearch.searxng.engineHosts",
        ),
        (
            {"webSearch": {"enabled": True, "provider": "api", "api": {"host": ""}}},
            "webSearch.api.host",
        ),
        (
            {
                "webSearch": {
                    "enabled": True,
                    "provider": "api",
                    "api": {"host": "api.search.example.invalid", "key": "sk-literal"},
                }
            },
            "webSearch.api.key",
        ),
        (
            {"webSearch": {**SEARXNG["webSearch"], "fetcher": {"deniedCidrs": []}}},
            "webSearch.fetcher.deniedCidrs",
        ),
    ]
    for values, named in cases:
        proc = _render(tmp_path, values, "vault.enabled=true")
        assert proc.returncode != 0, values
        assert named in proc.stderr, (values, proc.stderr[-300:])


def test_the_console_turns_the_direct_search_off_and_gets_the_tool_timeout(
    docs: list[dict[str, Any]],
) -> None:
    config = _one(docs, "ConfigMap", "audittrace-librechat-yaml")
    librechat = yaml.safe_load(config["data"]["librechat.yaml"])
    assert librechat["interface"]["webSearch"] is False
    assert "web_search" not in librechat["endpoints"]["agents"]["capabilities"]
    env = _env(docs, "audittrace-librechat")
    assert env["ENDPOINTS"]["value"] == "custom,agents"
    assert env["AUDITTRACE_WEB_SEARCH_TIMEOUT_MS"]["value"] == "40000"
    for name in (
        "SEARXNG_INSTANCE_URL",
        "SERPER_API_KEY",
        "TAVILY_API_KEY",
        "KEENABLE_API_KEY",
        "FIRECRAWL_API_KEY",
        "JINA_API_KEY",
        "COHERE_API_KEY",
    ):
        assert name not in env


def test_the_bff_gets_the_exchange_audience(docs: list[dict[str, Any]]) -> None:
    env = _env(docs, "audittrace-librechat-bff")
    assert (
        env["AUDITTRACE_BFF_WEB_SEARCH_EXCHANGE_AUDIENCE"]["value"]
        == "audittrace-librechat-search"
    )
