"""B6 WEB-SEARCH-AUDITED, round 2 -- the in-cluster SearXNG (spec section 12, the chart
contract: ``provider: searxng`` + ``searxng.enabled`` renders a Deployment and a Service).

What the chart must hold, each with a guard that fails when it is removed:

* off by default: nothing named searxng in any default cell, and not with ``provider=api`` or
  ``searxng.enabled=false``;
* the image is pinned by digest (``repo:tag@sha256:<64 hex>``), and a value without a digest
  fails the render by name;
* ``format=json`` is enabled in its settings (spec section 18 item 3), the limiter is off (no
  Valkey), and the secret key is never a value in the ConfigMap or the Deployment: it is
  read from a Secret;
* non-root, read-only root file system, no privilege escalation, every capability dropped,
  resource limits, its own service account, no Vault agent, no token mounted;
* only the memory server may call it (NetworkPolicy ingress and AuthorizationPolicy);
* its egress is the fetcher's three rules (public IPv4 on 443 minus the deny list, DNS,
  istiod) and its Sidecar is REGISTRY_ONLY, so only the ``engineHosts`` ServiceEntries are
  reachable by name;
* the memory server's SearXNG url defaults to the in-cluster Service and an explicit url wins.

Neuters (each alone, then restored): drop the digest -> ``test_the_image_is_pinned_by_digest``
RED; drop ``json`` from the formats -> ``test_format_json_is_enabled`` RED; make the root file
system writable -> ``test_the_pod_is_locked_down`` RED; widen the ingress -> the ingress
tests RED; set the Sidecar to ALLOW_ANY -> ``test_the_sidecar_only_reaches_registered_hosts``
RED; drop the memory server's url default -> ``test_the_memory_server_defaults_to_the_service`` RED.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import render_cell
from tests.test_chart_web_search import API, SEARXNG, _docs, _env, _one, _render

NAME = "audittrace-searxng"
DIGEST = re.compile(r"^docker\.io/searxng/searxng:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


@pytest.fixture
def docs(tmp_path: Path) -> list[dict[str, Any]]:
    return _docs(_render(tmp_path, SEARXNG, "vault.enabled=true"))


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    pod: dict[str, Any] = _one(docs, "Deployment", NAME)["spec"]["template"]
    return pod


def _container(docs: list[dict[str, Any]]) -> dict[str, Any]:
    (container,) = _pod(docs)["spec"]["containers"]
    return container


def _settings(docs: list[dict[str, Any]]) -> dict[str, Any]:
    cm = _one(docs, "ConfigMap", NAME)
    return yaml.safe_load(cm["data"]["settings.yml"])  # type: ignore[no-any-return]


class TestOffByDefault:
    def test_no_default_cell_names_searxng(self) -> None:
        assert "searxng" not in json.dumps(render_cell("c4-vault-console")).lower()

    def test_the_api_provider_ships_no_searxng(self, tmp_path: Path) -> None:
        rendered = _docs(_render(tmp_path, API, "vault.enabled=true"))
        assert not [d for d in rendered if "searxng" in d["metadata"]["name"]]

    def test_an_external_searxng_ships_no_workload(self, tmp_path: Path) -> None:
        values = {
            "webSearch": {
                **SEARXNG["webSearch"],
                "searxng": {
                    "enabled": False,
                    "url": "https://search.example.invalid",
                    "engineHosts": [],
                    "engines": [{"name": "duckduckgo"}, {"name": "startpage"}],
                },
            }
        }
        rendered = _docs(_render(tmp_path, values, "vault.enabled=true"))
        assert not [d for d in rendered if "searxng" in d["metadata"]["name"]]
        env = _env(rendered, "audittrace-memory-server")
        assert (
            env["AUDITTRACE_WEB_SEARCH_SEARXNG_URL"]["value"]
            == "https://search.example.invalid"
        )


class TestTheWorkload:
    def test_the_objects_exist(self, docs: list[dict[str, Any]]) -> None:
        for kind in ("Deployment", "Service", "ServiceAccount", "ConfigMap", "Secret"):
            _one(docs, kind, NAME)

    def test_the_image_is_pinned_by_digest(self, docs: list[dict[str, Any]]) -> None:
        assert DIGEST.match(_container(docs)["image"]), _container(docs)["image"]

    def test_a_missing_digest_fails_the_render_by_name(self, tmp_path: Path) -> None:
        values = {
            "webSearch": {
                **SEARXNG["webSearch"],
                "searxng": {
                    **SEARXNG["webSearch"]["searxng"],
                    "image": {"digest": ""},
                },
            }
        }
        proc = _render(tmp_path, values, "vault.enabled=true")
        assert proc.returncode != 0
        assert "webSearch.searxng.image.digest" in proc.stderr

    def test_format_json_is_enabled(self, docs: list[dict[str, Any]]) -> None:
        settings = _settings(docs)
        assert "json" in settings["search"]["formats"]
        # ADDENDUM-4 2.1: the chart ceiling is the keep_only map of SEARXNG's engines
        assert settings["use_default_settings"] == {
            "engines": {"keep_only": ["duckduckgo", "startpage"]}
        }
        assert settings["server"]["limiter"] is False
        assert settings["server"]["public_instance"] is False

    def test_the_secret_key_is_never_in_the_config(
        self, docs: list[dict[str, Any]]
    ) -> None:
        assert "secret_key" not in _settings(docs)["server"]
        env = {e["name"]: e for e in _container(docs)["env"]}
        ref = env["SEARXNG_SECRET"]["valueFrom"]["secretKeyRef"]
        secret = _one(docs, "Secret", NAME)
        assert ref["name"] == NAME and ref["key"] in secret["stringData"]
        assert len(secret["stringData"][ref["key"]]) >= 32
        assert "value" not in env["SEARXNG_SECRET"]

    def test_the_pod_is_locked_down(self, docs: list[dict[str, Any]]) -> None:
        pod, container = _pod(docs), _container(docs)
        context = container["securityContext"]
        assert context["readOnlyRootFilesystem"] is True
        assert context["allowPrivilegeEscalation"] is False
        assert context["capabilities"] == {"drop": ["ALL"]}
        assert context["runAsNonRoot"] is True and context["runAsUser"] != 0
        assert context["seccompProfile"] == {"type": "RuntimeDefault"}
        assert pod["spec"]["serviceAccountName"] == NAME
        assert pod["spec"]["automountServiceAccountToken"] is False
        assert container["resources"]["limits"]["memory"]
        assert container["resources"]["limits"]["cpu"]
        annotations = pod["metadata"].get("annotations", {})
        assert not [
            a for a in annotations if a.partition("/")[0] == "vault.hashicorp.com"
        ]

    def test_the_settings_are_mounted_read_only(
        self, docs: list[dict[str, Any]]
    ) -> None:
        container = _container(docs)
        mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
        assert mounts["/etc/searxng"]["readOnly"] is True
        writable = [p for p, m in mounts.items() if not m.get("readOnly")]
        volumes = {v["name"]: v for v in _pod(docs)["spec"]["volumes"]}
        for path in writable:
            name = next(
                m["name"] for m in container["volumeMounts"] if m["mountPath"] == path
            )
            assert "emptyDir" in volumes[name], path

    def test_the_memory_server_defaults_to_the_service(
        self, docs: list[dict[str, Any]]
    ) -> None:
        env = _env(docs, "audittrace-memory-server")
        assert (
            env["AUDITTRACE_WEB_SEARCH_SEARXNG_URL"]["value"]
            == "http://audittrace-searxng:8080"
        )

    def test_an_explicit_url_wins(self, tmp_path: Path) -> None:
        values = {
            "webSearch": {
                **SEARXNG["webSearch"],
                "searxng": {
                    **SEARXNG["webSearch"]["searxng"],
                    "url": "http://elsewhere.example.invalid:9",
                },
            }
        }
        rendered = _docs(_render(tmp_path, values, "vault.enabled=true"))
        env = _env(rendered, "audittrace-memory-server")
        assert (
            env["AUDITTRACE_WEB_SEARCH_SEARXNG_URL"]["value"]
            == "http://elsewhere.example.invalid:9"
        )


class TestOnlyTheMemoryServerMayCallIt:
    def test_the_network_policy_ingress(self, docs: list[dict[str, Any]]) -> None:
        policy = _one(docs, "NetworkPolicy", NAME)
        assert (
            policy["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
            == "searxng"
        )
        (rule,) = policy["spec"]["ingress"]
        (source,) = rule["from"]
        assert source == {
            "podSelector": {
                "matchLabels": {
                    "app.kubernetes.io/instance": "audittrace",
                    "app.kubernetes.io/component": "memory-server",
                }
            }
        }
        assert rule["ports"] == [{"protocol": "TCP", "port": 8080}]

    def test_the_authorization_policy_admits_the_memory_server_only(
        self, docs: list[dict[str, Any]]
    ) -> None:
        policy = _one(docs, "AuthorizationPolicy", "audittrace-allow-searxng")
        assert policy["spec"]["action"] == "ALLOW"
        (rule,) = policy["spec"]["rules"]
        (source,) = rule["from"]
        assert source["source"]["principals"] == [
            "cluster.local/ns/audittrace/sa/memory-server"
        ]
        assert rule["to"] == [{"operation": {"ports": ["8080"]}}]
        assert policy["spec"]["selector"]["matchLabels"] == {
            "app.kubernetes.io/component": "searxng"
        }


class TestItsEgress:
    def test_exactly_three_egress_rules_and_no_wider(
        self, docs: list[dict[str, Any]]
    ) -> None:
        policy = _one(docs, "NetworkPolicy", NAME)
        assert policy["spec"]["policyTypes"] == ["Ingress", "Egress"]
        public, dns, istiod = policy["spec"]["egress"]
        assert public["to"][0]["ipBlock"]["cidr"] == "0.0.0.0/0"
        denied = public["to"][0]["ipBlock"]["except"]
        fetcher = _one(docs, "NetworkPolicy", "audittrace-web-fetcher")
        assert denied == fetcher["spec"]["egress"][0]["to"][0]["ipBlock"]["except"]
        assert public["ports"] == [{"protocol": "TCP", "port": 443}]
        assert {p["port"] for p in dns["ports"]} == {53}
        assert istiod["ports"] == [{"protocol": "TCP", "port": 15012}]
        assert len(policy["spec"]["egress"]) == 3

    def test_the_sidecar_only_reaches_registered_hosts(
        self, docs: list[dict[str, Any]]
    ) -> None:
        sidecar = _one(docs, "Sidecar", NAME)
        assert sidecar["spec"]["outboundTrafficPolicy"]["mode"] == "REGISTRY_ONLY"
        assert sidecar["spec"]["workloadSelector"]["labels"] == {
            "app.kubernetes.io/instance": "audittrace",
            "app.kubernetes.io/component": "searxng",
        }
        (egress,) = sidecar["spec"]["egress"]
        # one entry per engine host, never `./*` (every Service of the namespace)
        assert sorted(egress["hosts"]) == [
            "./duckduckgo.com",
            "./www.startpage.com",
            "istio-system/*",
        ]

    def test_the_engine_hosts_are_the_registered_entries(
        self, docs: list[dict[str, Any]]
    ) -> None:
        hosts = sorted(
            h for d in docs if d["kind"] == "ServiceEntry" for h in d["spec"]["hosts"]
        )
        assert hosts == ["duckduckgo.com", "www.startpage.com"]

    def test_the_mesh_off_render_has_no_mesh_objects_for_it(
        self, tmp_path: Path
    ) -> None:
        rendered = _docs(
            _render(tmp_path, SEARXNG, "vault.enabled=true", "istio.enabled=false")
        )
        assert not [
            d
            for d in rendered
            if d["kind"] in ("Sidecar", "AuthorizationPolicy")
            and "searxng" in d["metadata"]["name"]
        ]
        pod = _pod(rendered)
        assert pod["metadata"]["annotations"]["sidecar.istio.io/inject"] == "false"
