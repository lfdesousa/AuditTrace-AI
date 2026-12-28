"""PER-ROUTE UPSTREAM KEY -- what the chart renders for model routes and their keys.

One plan helper (``audittrace.modelRoutePlan``) feeds ``AUDITTRACE_MODEL_ROUTES``, the
Vault Agent env template and the route ServiceEntries. Each test names its neuter:
render for an off route, skip a ServiceEntry on the host alone, always render the
string-form Mistral route, drop a ``fail`` or the reserved-name check, drop
``.Values.vault.enabled`` from the Mistral condition (cell M7).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, helm_run

HOST = "api.external.invalid"
URL = f"https://{HOST}/2/ai/1/openai/v1"
KEY = "AUDITTRACE_ROUTE_KEY_INFOMANIAK"
MISTRAL_KEY = "AUDITTRACE_ROUTE_KEY_MISTRAL"
KEYREF = {"vaultPath": "llm/routes/infomaniak", "vaultKey": "api_key"}
PREFIXES = ("swiss-ai/apertus", "qwen/qwen3.5-397b")


def _definition(enabled: Any = False, **route: Any) -> dict[str, Any]:
    body = {"base_url": URL, "api_key_env": KEY, "enabled": enabled, **route}
    return {
        "memoryServer": {
            "modelRoutes": {p: dict(body) for p in PREFIXES},
            "modelRouteKeys": {KEY: dict(KEYREF)},
        }
    }


def _state(on: bool) -> dict[str, Any]:
    return {"memoryServer": {"modelRoutes": {p: {"enabled": on} for p in PREFIXES}}}


def _render(
    tmp_path: Path,
    *values: dict[str, Any],
    sets: tuple[str, ...] = ("vault.enabled=true",),
):
    files = []
    for i, doc in enumerate(values):
        f = tmp_path / f"v{i}.yaml"
        f.write_text(yaml.safe_dump(doc))
        files.append(f)
    return helm_run((*BASE_SET, *sets), files=tuple(files))


class _Cell:
    def __init__(self, proc) -> None:
        assert proc.returncode == 0, proc.stderr
        docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
        dep = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "audittrace-memory-server"
        )
        env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
        raw = next(e["value"] for e in env if e["name"] == "AUDITTRACE_MODEL_ROUTES")
        self.routes: dict[str, Any] = json.loads(raw)
        annotations = dep["spec"]["template"]["metadata"].get("annotations") or {}
        self.template = annotations.get(
            "vault.hashicorp.com/agent-inject-template-env", ""
        )
        self.exports = sorted(
            re.findall(r"export (AUDITTRACE_ROUTE_KEY_[A-Z0-9_]+)=", self.template)
        )
        self.entries = {
            d["metadata"]["name"]: (
                d["spec"]["hosts"],
                sorted(p["number"] for p in d["spec"]["ports"]),
            )
            for d in docs
            if d["kind"] == "ServiceEntry"
            and d["metadata"]["name"].startswith("model-route-")
        }
        self.docs = docs


ONE_ENTRY = {"model-route-api-external-invalid": ([HOST], [443])}


class TestCells:
    def test_c01_default_renders_nothing(self, tmp_path):
        cell = _Cell(_render(tmp_path))
        assert (cell.routes, cell.exports, cell.entries) == ({}, [], {})

    def test_c02_definition_alone_is_off(self, tmp_path):
        cell = _Cell(_render(tmp_path, _definition()))
        assert cell.exports == [] and cell.entries == {}
        assert [r["enabled"] for r in cell.routes.values()] == [False, False]

    def test_c03_on_renders_one_entry_and_one_export(self, tmp_path):
        cell = _Cell(_render(tmp_path, _definition(), _state(True)))
        assert cell.exports == [KEY] and cell.entries == ONE_ENTRY
        assert cell.template.count(f"export {KEY}='{{{{ .Data.data.api_key }}}}'") == 1
        assert 'with secret "kv/data/audittrace/llm/routes/infomaniak"' in cell.template
        spec = next(
            d["spec"]
            for d in cell.docs
            if d["kind"] == "ServiceEntry"
            and d["metadata"]["name"].startswith("model-route-")
        )
        assert spec["exportTo"] == ["."] and spec["location"] == "MESH_EXTERNAL"
        assert spec["resolution"] == "DNS"
        assert spec["ports"] == [{"number": 443, "name": "tls-443", "protocol": "TLS"}]

    def test_c04_c05_off_again(self, tmp_path):
        for files in (
            (_definition(), _state(False)),
            (_definition(), _state(True), _state(False)),
        ):
            cell = _Cell(_render(tmp_path, *files))
            assert cell.exports == [] and cell.entries == {}

    def test_c06_enabled_omitted_is_on(self, tmp_path):
        doc = _definition()
        for route in doc["memoryServer"]["modelRoutes"].values():
            del route["enabled"]
        cell = _Cell(_render(tmp_path, doc))
        assert cell.exports == [KEY] and cell.entries == ONE_ENTRY

    def test_c07_one_prefix_on(self, tmp_path):
        doc = _definition()
        doc["memoryServer"]["modelRoutes"][PREFIXES[0]]["enabled"] = True
        cell = _Cell(_render(tmp_path, doc))
        assert cell.exports == [KEY] and cell.entries == ONE_ENTRY

    def test_c08_host_and_port_already_registered(self, tmp_path):
        egress = _egress(HOST, 443)
        cell = _Cell(_render(tmp_path, _definition(True), egress))
        assert cell.entries == {} and cell.exports == [KEY]

    def test_c09_string_http_route_has_no_entry(self, tmp_path):
        doc = {"memoryServer": {"modelRoutes": {"m": "http://svc:8000/v1"}}}
        cell = _Cell(_render(tmp_path, doc))
        assert cell.routes == {"m": "http://svc:8000/v1"}
        assert cell.entries == {} and cell.exports == []

    def test_c10_string_https_route_keeps_its_port(self, tmp_path):
        doc = {
            "memoryServer": {
                "modelRoutes": {"m": "https://other.external.invalid:8443/v1"}
            }
        }
        cell = _Cell(_render(tmp_path, doc))
        assert cell.entries == {
            "model-route-other-external-invalid": (
                ["other.external.invalid"],
                [8443],
            )
        }

    def test_s6a_one_host_two_ports(self, tmp_path):
        doc = {
            "memoryServer": {
                "modelRoutes": {
                    "a": f"https://{HOST}/v1",
                    "b": f"https://{HOST}:8443/v1",
                }
            }
        }
        cell = _Cell(_render(tmp_path, doc))
        assert cell.entries == {
            "model-route-api-external-invalid": ([HOST], [443, 8443])
        }

    def test_s6b_only_the_unregistered_port_is_rendered(self, tmp_path):
        doc = {"memoryServer": {"modelRoutes": {"a": f"https://{HOST}:8443/v1"}}}
        cell = _Cell(_render(tmp_path, doc, _egress(HOST, 443)))
        assert cell.entries == {"model-route-api-external-invalid": ([HOST], [8443])}

    def test_s1a_null_route_and_key_are_dropped(self, tmp_path):
        remove = {
            "memoryServer": {
                "modelRoutes": {p: None for p in PREFIXES},
                "modelRouteKeys": {KEY: None},
            }
        }
        cell = _Cell(_render(tmp_path, _definition(), _state(True), remove))
        assert (cell.routes, cell.exports, cell.entries) == ({}, [], {})

    def test_istio_off_renders_no_entry(self, tmp_path):
        cell = _Cell(
            _render(
                tmp_path,
                _definition(True),
                sets=("vault.enabled=true", "istio.enabled=false"),
            )
        )
        assert cell.entries == {}


def _egress(host: str, port: int) -> dict[str, Any]:
    return {
        "egress": {
            "serviceEntries": [
                {
                    "name": "registered",
                    "hosts": [host],
                    "ports": [{"number": port, "name": "tls", "protocol": "TLS"}],
                }
            ]
        }
    }


MISTRAL = ("externalLLM.enabled=true", "externalLLM.mistral.enabled=true")
LLM_ON = "memoryServer.llmApiKey.enabled=true"
LLM_OFF = "memoryServer.llmApiKey.enabled=false"


class TestMistral:
    def _cell(self, tmp_path, *sets, values=()):
        return _Cell(_render(tmp_path, *values, sets=(*MISTRAL, *sets)))

    def test_m1_key_on_object_form_and_export(self, tmp_path):
        cell = self._cell(tmp_path, "vault.enabled=true", LLM_ON)
        assert cell.routes["mistral"]["api_key_env"] == MISTRAL_KEY
        assert cell.routes["mistral"]["base_url"].startswith("http://audittrace-llm-")
        assert cell.exports == [MISTRAL_KEY]

    def test_m2_key_off_string_form(self, tmp_path):
        cell = self._cell(tmp_path, "vault.enabled=true", LLM_OFF)
        assert isinstance(cell.routes["mistral"], str) and cell.exports == []

    def test_m3_with_an_operator_route(self, tmp_path):
        cell = self._cell(
            tmp_path, "vault.enabled=true", LLM_ON, values=(_definition(True),)
        )
        assert cell.exports == [KEY, MISTRAL_KEY]

    def test_m6_an_operator_mistral_route_wins(self, tmp_path):
        doc = {"memoryServer": {"modelRoutes": {"mistral": "http://own:1/v1"}}}
        cell = self._cell(tmp_path, "vault.enabled=true", LLM_ON, values=(doc,))
        assert cell.routes == {"mistral": "http://own:1/v1"} and cell.exports == []

    @pytest.mark.parametrize("llm", [LLM_ON, LLM_OFF])
    def test_m7_m8_vault_off_string_form(self, tmp_path, llm):
        cell = self._cell(tmp_path, "vault.enabled=false", llm)
        assert isinstance(cell.routes["mistral"], str) and cell.exports == []


def _with(**changes: Any) -> dict[str, Any]:
    doc = _definition(True)
    for name, value in changes.items():
        doc["memoryServer"][name] = value
    return doc


def _route(**route: Any) -> dict[str, Any]:
    return {"memoryServer": {"modelRoutes": {"bad-route": route}}}


def _keyed(env: str, ref: dict[str, Any]) -> dict[str, Any]:
    return {
        "memoryServer": {
            "modelRoutes": {"bad-route": {"base_url": URL, "api_key_env": env}},
            "modelRouteKeys": {env: ref},
        }
    }


REFUSED: list[tuple[str, dict[str, Any], str]] = [
    ("g9a_key_missing", _with(modelRouteKeys={}), KEY),
    (
        "g9b_extra_key",
        _with(modelRouteKeys={KEY: KEYREF, KEY + "_X": KEYREF}),
        KEY + "_X",
    ),
    (
        "g9d_vault_path",
        _keyed(KEY, {**KEYREF, "vaultPath": "llm/api-key"}),
        "vaultPath",
    ),
    ("g9d_vault_key", _keyed(KEY, {**KEYREF, "vaultKey": "A-B"}), "vaultKey"),
    (
        "g9e_env_name",
        _keyed("AUDITTRACE_POSTGRES_URL", KEYREF),
        "AUDITTRACE_POSTGRES_URL",
    ),
    ("g9e_route_env_name", _route(base_url=URL, api_key_env="HOME"), "bad-route"),
    ("ga8a_null", _definition(None), "enabled"),
    ("ga8b_string", _definition("false"), "enabled"),
    ("ga8c_zero", _definition(0), "enabled"),
    ("m4_reserved_route", _keyed(MISTRAL_KEY, KEYREF), "reserved"),
    (
        # no modelRouteKeys entry: only the check on the route itself can say "reserved"
        "m4b_reserved_route_without_a_key_entry",
        _route(base_url=URL, api_key_env=MISTRAL_KEY),
        "reserved",
    ),
    (
        "m5_reserved_key",
        _with(modelRouteKeys={KEY: KEYREF, MISTRAL_KEY: KEYREF}),
        "reserved",
    ),
    ("s1b_state_without_definition", _state(True), "base_url is missing"),
    ("s1c_empty_url", _route(base_url=""), "bad-route"),
    ("s1d_credentials", _route(base_url="https://u:p@h/v1"), "bad-route"),
    ("s1d_query", _route(base_url="https://h/v1?x=1"), "bad-route"),
    ("s1d_scheme", _route(base_url="ftp://h/v1"), "bad-route"),
    (
        "s1d_string_scheme",
        {"memoryServer": {"modelRoutes": {"bad-route": "ftp://h"}}},
        "bad-route",
    ),
    ("s1e_unknown_field", _route(base_url=URL, api_key="x"), "unknown field"),
    (
        "route_is_a_list",
        {"memoryServer": {"modelRoutes": {"bad-route": [1]}}},
        "bad-route",
    ),
    ("port_out_of_range", _route(base_url="https://h.invalid:99999/v1"), "bad-route"),
    ("http_port_out_of_range", _route(base_url="http://h:99999/v1"), "bad-route"),
    (
        "disabled_https_port_out_of_range",
        _route(base_url="https://h.invalid:99999/v1", enabled=False),
        "bad-route",
    ),
    ("api_key_env_null", _route(base_url=URL, api_key_env=None), "api_key_env"),
    (
        "empty_prefix",
        {"memoryServer": {"modelRoutes": {"": "http://svc:8000/v1"}}},
        "empty route prefix",
    ),
    ("upper_case_host", _route(base_url="https://API.invalid/v1"), "bad-route"),
    ("name_too_long", _route(base_url="https://" + "a" * 60 + ".invalid/v1"), "63"),
    (
        "s6c_name_collision",
        {
            "memoryServer": {
                "modelRoutes": {
                    "a": "https://a.b-c.invalid/v1",
                    "b": "https://a-b.c.invalid/v1",
                }
            }
        },
        "same ServiceEntry name",
    ),
]


@pytest.mark.parametrize(
    ("values", "names"),
    [(v, n) for _, v, n in REFUSED],
    ids=[i for i, _, _ in REFUSED],
)
def test_a_bad_route_fails_the_render_naming_it(tmp_path, values, names):
    proc = _render(tmp_path, values)
    assert proc.returncode != 0, "rendered"
    assert "memoryServer" in proc.stderr and names in proc.stderr, proc.stderr


def test_g9c_route_keys_need_vault(tmp_path):
    proc = _render(tmp_path, _definition(True), sets=("vault.enabled=false",))
    assert proc.returncode != 0
    assert "modelRouteKeys needs vault.enabled=true" in proc.stderr


#: (netloc, accepted). The app and the chart must give the same answer.
PORTS = [
    ("h.invalid", True),
    ("h.invalid:1", True),
    ("h.invalid:65535", True),
    ("h.invalid:00443", True),
    ("h.invalid:000809", True),
    ("h.invalid:0", False),
    ("h.invalid:000", False),
    ("h.invalid:65536", False),
    ("h.invalid:99999999999999999999", False),
]


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize(("netloc", "accepted"), PORTS, ids=[n for n, _ in PORTS])
def test_the_chart_and_the_app_agree_on_the_port(tmp_path, scheme, netloc, accepted):
    """Neuter: drop the 0 rule or the digit-length rule on one side."""
    from pydantic import ValidationError

    from audittrace.config import Settings

    url = f"{scheme}://{netloc}/v1"
    proc = _render(tmp_path, {"memoryServer": {"modelRoutes": {"port-route": url}}})
    if accepted:
        assert proc.returncode == 0, proc.stderr
        assert Settings(model_routes={"port-route": url})
    else:
        assert proc.returncode != 0 and "outside 1-65535" in proc.stderr
        with pytest.raises(ValidationError, match="port must be a number in 1-65535"):
            Settings(model_routes={"port-route": url})


@pytest.mark.parametrize(
    ("netloc", "port"), [("h.invalid:00443", 443), ("h.invalid:000809", 809)]
)
def test_a_port_with_leading_zeros_keeps_its_value(tmp_path, netloc, port):
    routes = {"z": f"https://{netloc}/v1"}
    cell = _Cell(_render(tmp_path, {"memoryServer": {"modelRoutes": routes}}))
    assert cell.entries == {"model-route-h-invalid": (["h.invalid"], [port])}
