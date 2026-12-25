"""B6 WEB-SEARCH-AUDITED ADDENDUM-4 -- the engine CEILING is a chart value.

``webSearch.searxng.engines`` is a list of ``{name, hosts}``:

* the in-cluster SearXNG loads ONLY the named engines (``use_default_settings.engines.keep_only``,
  the key the pinned image's settings loader reads);
* the memory server receives the same names as ``AUDITTRACE_WEB_SEARCH_ENGINES`` (a JSON
  list), so it can validate the runtime selection of the read policy;
* with ``searxng.enabled=true`` the union of the engines' ``hosts`` EQUALS ``engineHosts``:
  an engine host outside ``engineHosts`` fails the render, and so does an ``engineHosts`` entry
  that no engine names (an egress opening needs an engine that explains it);
* the rendered egress (ServiceEntries, Sidecar) is unchanged;
* a ceiling change restarts SearXNG (the pod checksum covers the settings).

Neuters (each alone, then restored; the measured table is in ADDENDUM-4):
* C1 render ``use_default_settings: true`` again -> ``test_searxng_loads_only_the_ceiling``;
* C2 drop the env -> ``test_the_memory_server_gets_the_ceiling_as_json``;
* C3 drop the "required" check -> ``test_a_searxng_render_without_engines_fails_by_name``;
* C4 drop either half of the host equality -> ``test_the_engine_hosts_equal_the_egress_hosts``;
* C5 keep the checksum on ``engineHosts`` only -> ``test_a_ceiling_change_restarts_searxng``.

The boot log of the rc1 deploy (measured on the pinned image, ADDENDUM-4 section 2.8):
* no plugin is loaded (``plugins: {}``): the tracker-pattern plugin fetches three hosts at
  start, and ``active: false`` does NOT stop that;
* ``contactUrl`` is rendered as ``general.contact_url``; the three engines that read it fail
  the render without it; the two onion engines always fail the render.
Neuters C7 to C11 are named in the addendum.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_chart_web_search import _docs, _env, _one, _render

NAME = "audittrace-searxng"
ENGINES = [
    {"name": "duckduckgo", "hosts": ["duckduckgo.com", "html.duckduckgo.com"]},
    {"name": "bing images", "hosts": ["www.bing.com"]},
]
HOSTS = ["duckduckgo.com", "html.duckduckgo.com", "www.bing.com"]
VALUES: dict[str, Any] = {
    "webSearch": {
        "enabled": True,
        "provider": "searxng",
        "searxng": {"enabled": True, "engineHosts": HOSTS, "engines": ENGINES},
    }
}


def values(**searxng: Any) -> dict[str, Any]:
    doc = copy.deepcopy(VALUES)
    doc["webSearch"]["searxng"].update(searxng)
    return doc


def render(tmp_path: Path, doc: dict[str, Any]) -> list[dict[str, Any]]:
    return _docs(_render(tmp_path, doc, "vault.enabled=true"))


def refused(tmp_path: Path, doc: dict[str, Any], *named: str) -> None:
    proc = _render(tmp_path, doc, "vault.enabled=true")
    assert proc.returncode != 0, "the render must fail"
    for text in named:
        assert text in proc.stderr, (text, proc.stderr[-400:])


def test_searxng_loads_only_the_ceiling(tmp_path: Path) -> None:
    cm = _one(render(tmp_path, VALUES), "ConfigMap", NAME)
    settings = yaml.safe_load(cm["data"]["settings.yml"])
    assert settings["use_default_settings"] == {
        "engines": {"keep_only": ["duckduckgo", "bing images"]}
    }
    assert "engines" not in settings, "no engine is defined or re-enabled by the chart"
    assert settings["search"]["formats"] == ["html", "json"]


def test_the_memory_server_gets_the_ceiling_as_json(tmp_path: Path) -> None:
    env = _env(render(tmp_path, VALUES), "audittrace-memory-server")
    assert json.loads(env["AUDITTRACE_WEB_SEARCH_ENGINES"]["value"]) == [
        "duckduckgo",
        "bing images",
    ]


def test_the_paid_api_gets_no_ceiling(tmp_path: Path) -> None:
    """GREEN at base (control): no engine concept reaches a deployment on the paid API."""
    doc = {
        "webSearch": {
            "enabled": True,
            "provider": "api",
            "api": {"host": "api.search.example.invalid"},
        }
    }
    env = _env(render(tmp_path, doc), "audittrace-memory-server")
    assert "AUDITTRACE_WEB_SEARCH_ENGINES" not in env


def test_a_searxng_render_without_engines_fails_by_name(tmp_path: Path) -> None:
    refused(tmp_path, values(engines=[]), "webSearch.searxng.engines")
    external = values(enabled=False, url="https://search.example.invalid", engines=[])
    external["webSearch"]["searxng"]["engineHosts"] = []
    refused(tmp_path, external, "webSearch.searxng.engines")


@pytest.mark.parametrize(
    ("engines", "hosts", "named"),
    [
        (
            [*ENGINES, {"name": "google", "hosts": ["www.google.com"]}],
            HOSTS,
            "www.google.com",
        ),
        (ENGINES[:1], HOSTS, "www.bing.com"),
        ([ENGINES[0], {"name": "bing images", "hosts": []}], HOSTS, "bing images"),
        ([ENGINES[0], {"name": "bing images"}], HOSTS, "bing images"),
    ],
    ids=[
        "engine-host-not-open",
        "open-host-without-engine",
        "no-hosts",
        "hosts-absent",
    ],
)
def test_the_engine_hosts_equal_the_egress_hosts(
    tmp_path: Path, engines: list[dict[str, Any]], hosts: list[str], named: str
) -> None:
    refused(tmp_path, values(engines=engines, engineHosts=hosts), named)


@pytest.mark.parametrize(
    "engines",
    [
        [{"name": "a,b", "hosts": ["duckduckgo.com"]}],
        [{"name": "!go", "hosts": ["duckduckgo.com"]}],
        [{"name": "", "hosts": ["duckduckgo.com"]}],
        [{"name": 7, "hosts": ["duckduckgo.com"]}],
        ["duckduckgo"],
        [ENGINES[0], ENGINES[0]],
        [{"name": f"e{i}", "hosts": ["duckduckgo.com"]} for i in range(33)],
    ],
    ids=["comma", "bang", "empty", "number", "not-a-map", "duplicate", "thirty-three"],
)
def test_a_malformed_ceiling_fails_the_render(tmp_path: Path, engines: Any) -> None:
    refused(
        tmp_path,
        values(engines=engines, engineHosts=["duckduckgo.com"]),
        "webSearch.searxng.engines",
    )


def test_an_external_searxng_names_its_engines_and_opens_no_host(
    tmp_path: Path,
) -> None:
    base = {
        "enabled": False,
        "url": "https://search.example.invalid",
        "engineHosts": [],
    }
    named = values(**base, engines=[{"name": "duckduckgo"}, {"name": "google"}])
    docs = render(tmp_path, named)
    env = _env(docs, "audittrace-memory-server")
    assert json.loads(env["AUDITTRACE_WEB_SEARCH_ENGINES"]["value"]) == [
        "duckduckgo",
        "google",
    ]
    assert not [d for d in docs if "searxng" in d["metadata"]["name"]]
    refused(
        tmp_path, values(**base, engines=ENGINES), "webSearch.searxng.engines", "hosts"
    )


def test_the_rendered_egress_is_the_engine_hosts_and_nothing_else(
    tmp_path: Path,
) -> None:
    """GREEN at base (control): the ceiling adds no egress object and changes none."""
    docs = render(tmp_path, VALUES)
    entries = [
        d["spec"]["hosts"][0]
        for d in docs
        if d["kind"] == "ServiceEntry" and "web-search" in d["metadata"]["name"]
    ]
    assert sorted(entries) == sorted(HOSTS)
    sidecar = _one(docs, "Sidecar", NAME)
    assert sidecar["spec"]["outboundTrafficPolicy"] == {"mode": "REGISTRY_ONLY"}
    assert sidecar["spec"]["egress"] == [
        {"hosts": [*(f"./{h}" for h in HOSTS), "istio-system/*"]}
    ]


def test_a_ceiling_change_restarts_searxng(tmp_path: Path) -> None:
    def annotations(engines: list[dict[str, Any]]) -> dict[str, str]:
        pod = _one(render(tmp_path, values(engines=engines)), "Deployment", NAME)
        found: dict[str, str] = pod["spec"]["template"]["metadata"]["annotations"]
        return {k: v for k, v in found.items() if k.startswith("checksum/")}

    renamed = [ENGINES[0], {"name": "bing", "hosts": ["www.bing.com"]}]
    assert annotations(ENGINES) != annotations(renamed), "same hosts, another ceiling"
    assert annotations(ENGINES) == annotations(copy.deepcopy(ENGINES))


def test_no_plugin_is_loaded(tmp_path: Path) -> None:
    cm = _one(render(tmp_path, VALUES), "ConfigMap", NAME)
    settings = yaml.safe_load(cm["data"]["settings.yml"])
    assert settings["plugins"] == {}, (
        "a plugins map REPLACES the defaults: empty loads none"
    )


def test_the_limiter_stays_off_and_no_contact_is_invented(tmp_path: Path) -> None:
    cm = _one(render(tmp_path, VALUES), "ConfigMap", NAME)
    settings = yaml.safe_load(cm["data"]["settings.yml"])
    assert settings["server"]["limiter"] is False
    assert settings["server"]["public_instance"] is False
    assert "contact_url" not in settings["general"]


@pytest.mark.parametrize(
    "contact", ["mailto:search-admin@example.org", "https://example.org/contact"]
)
def test_the_contact_is_rendered_as_given(tmp_path: Path, contact: str) -> None:
    cm = _one(render(tmp_path, values(contactUrl=contact)), "ConfigMap", NAME)
    settings = yaml.safe_load(cm["data"]["settings.yml"])
    assert settings["general"]["contact_url"] == contact


@pytest.mark.parametrize("name", ["openstreetmap", "wikidata", "wikipedia"])
def test_an_engine_that_needs_a_contact_fails_the_render_without_one(
    tmp_path: Path, name: str
) -> None:
    engines = [*ENGINES, {"name": name, "hosts": ["contact.example.org"]}]
    hosts = [*HOSTS, "contact.example.org"]
    refused(tmp_path, values(engines=engines, engineHosts=hosts), name, "contactUrl")
    given = values(
        engines=engines, engineHosts=hosts, contactUrl="mailto:a@example.org"
    )
    cm = _one(render(tmp_path, given), "ConfigMap", NAME)
    assert (
        name
        in yaml.safe_load(cm["data"]["settings.yml"])["use_default_settings"][
            "engines"
        ]["keep_only"]
    )


@pytest.mark.parametrize(
    "contact",
    [
        "search-admin@example.org",
        "mailto:a b@example.org",
        "http://example.org/contact",
        "mailto:",
    ],
    ids=["no-scheme", "space", "http", "empty-address"],
)
def test_a_malformed_contact_fails_the_render(tmp_path: Path, contact: str) -> None:
    refused(tmp_path, values(contactUrl=contact), "webSearch.searxng.contactUrl")


@pytest.mark.parametrize("name", ["ahmia", "torch"])
def test_an_onion_engine_fails_the_render(tmp_path: Path, name: str) -> None:
    engines = [*ENGINES, {"name": name, "hosts": ["onion.example.org"]}]
    hosts = [*HOSTS, "onion.example.org"]
    refused(
        tmp_path,
        values(engines=engines, engineHosts=hosts, contactUrl="mailto:a@example.org"),
        name,
        "onion",
    )
