"""egress.serviceEntries renders registry entries and fails closed on bad input.

Under a REGISTRY_ONLY mesh a hostname upstream is black-holed unless a
ServiceEntry registers it. Each entry is published to its own namespace only
(``exportTo: ["."]``); wildcard hosts would void REGISTRY_ONLY and are refused.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, helm_run, render_cell

ENTRY: dict[str, Any] = {
    "name": "hosted-model-a",
    "hosts": ["api.example.invalid"],
    "ports": [{"number": 443, "name": "https", "protocol": "TLS"}],
}
SECOND: dict[str, Any] = {
    "name": "object-store-a",
    "hosts": ["s3.example.invalid", "s3-alt.example.invalid"],
    "ports": [
        {"number": 443, "name": "https", "protocol": "TLS"},
        {"number": 80, "name": "http", "protocol": "HTTP"},
    ],
    "location": "MESH_EXTERNAL",
    "resolution": "STATIC",
}


def _render(tmp_path: Path, entries: list[dict[str, Any]], *extra: str):
    values = tmp_path / "egress-values.yaml"
    values.write_text(json.dumps({"egress": {"serviceEntries": entries}}))
    return helm_run((*BASE_SET, *extra), files=(values,))


def _entries(proc) -> list[dict[str, Any]]:
    return [
        d
        for d in yaml.safe_load_all(proc.stdout)
        if d and d.get("kind") == "ServiceEntry"
    ]


def test_default_renders_no_service_entry() -> None:
    assert [o for o in render_cell("c0-defaults") if o["kind"] == "ServiceEntry"] == []


def test_two_entries_render_namespaced_and_unexported(tmp_path: Path) -> None:
    proc = _render(tmp_path, [ENTRY, SECOND])
    assert proc.returncode == 0, proc.stderr
    rendered = {e["metadata"]["name"]: e for e in _entries(proc)}
    assert set(rendered) == {"hosted-model-a", "object-store-a"}
    for entry in rendered.values():
        assert entry["apiVersion"] == "networking.istio.io/v1beta1"
        assert entry["metadata"]["namespace"] == "audittrace"
        assert entry["spec"]["exportTo"] == ["."]
    a, b = rendered["hosted-model-a"]["spec"], rendered["object-store-a"]["spec"]
    assert (a["location"], a["resolution"]) == ("MESH_EXTERNAL", "DNS")
    assert a["hosts"] == ["api.example.invalid"]
    assert a["ports"] == [{"number": 443, "name": "https", "protocol": "TLS"}]
    assert b["resolution"] == "STATIC"
    assert b["hosts"] == ["s3.example.invalid", "s3-alt.example.invalid"]
    assert [p["number"] for p in b["ports"]] == [443, 80]


def test_istio_disabled_renders_nothing(tmp_path: Path) -> None:
    proc = _render(tmp_path, [ENTRY], "istio.enabled=false")
    assert proc.returncode == 0, proc.stderr
    assert _entries(proc) == []


def _mut(**changes: Any) -> dict[str, Any]:
    e = copy.deepcopy(ENTRY)
    for key, value in changes.items():
        if value is None:
            e.pop(key, None)
        else:
            e[key] = value
    return e


BAD: list[Any] = [
    pytest.param([_mut(name=None)], "has no name", id="missing-name"),
    pytest.param([_mut(name="Bad_Name")], "lowercase DNS label", id="bad-name"),
    pytest.param([ENTRY, ENTRY], "duplicate name", id="duplicate-name"),
    pytest.param([_mut(hosts=[])], "hosts is empty", id="empty-hosts"),
    pytest.param([_mut(hosts=["*"])], "non-wildcard", id="star-host"),
    pytest.param([_mut(hosts=["*.example.invalid"])], "non-wildcard", id="wild-host"),
    pytest.param([_mut(hosts=[""])], "non-wildcard", id="blank-host"),
    pytest.param([_mut(ports=[])], "ports is empty", id="empty-ports"),
    pytest.param(
        [_mut(ports=[{"number": 0, "name": "x", "protocol": "TLS"}])],
        "outside 1-65535",
        id="port-zero",
    ),
    pytest.param(
        [_mut(ports=[{"number": 65536, "name": "x", "protocol": "TLS"}])],
        "outside 1-65535",
        id="port-too-big",
    ),
    pytest.param(
        [_mut(ports=[{"number": 443, "name": "x", "protocol": "UDP"}])],
        "protocol",
        id="bad-protocol",
    ),
    pytest.param(
        [_mut(ports=[{"number": 443, "protocol": "TLS"}])],
        "has no name",
        id="port-no-name",
    ),
    pytest.param([_mut(location="ELSEWHERE")], "location", id="bad-location"),
    pytest.param([_mut(resolution="MAGIC")], "resolution", id="bad-resolution"),
]


@pytest.mark.parametrize("entries, needle", BAD)
def test_invalid_entry_fails_closed_naming_the_entry(
    tmp_path: Path, entries, needle: str
) -> None:
    proc = _render(tmp_path, entries)
    assert proc.returncode != 0
    assert needle in proc.stderr
    assert "egress.serviceEntries[" in proc.stderr


# The protocol allow-list is a pinned, closed set: widening it must turn this red.
ALLOWED_PROTOCOLS = ["HTTP", "HTTPS", "TLS", "TCP", "GRPC", "HTTP2"]
REFUSED_PROTOCOLS = ["UDP", "MONGO", "MYSQL", "tls", "Tls", "tcp"]


@pytest.mark.parametrize("protocol", ALLOWED_PROTOCOLS)
def test_every_allowed_protocol_renders(tmp_path: Path, protocol: str) -> None:
    ports = [{"number": 443, "name": "p", "protocol": protocol}]
    proc = _render(tmp_path, [_mut(ports=ports)])
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("protocol", REFUSED_PROTOCOLS)
def test_a_protocol_outside_the_allow_list_is_refused(
    tmp_path: Path, protocol: str
) -> None:
    ports = [{"number": 443, "name": "p", "protocol": protocol}]
    proc = _render(tmp_path, [_mut(ports=ports)])
    assert proc.returncode != 0
    assert "port protocol" in proc.stderr


def test_the_template_allow_list_is_exactly_the_pinned_set() -> None:
    template = (
        Path(__file__).resolve().parents[1]
        / "charts/audittrace/templates/external/serviceentry-llm.yaml"
    ).read_text(encoding="utf-8")
    match = re.search(r"\$protocols := list ((?:\"\w+\"\s*)+)", template)
    assert match, "the protocol allow-list is not where the pin test expects it"
    assert re.findall(r"\"(\w+)\"", match.group(1)) == ALLOWED_PROTOCOLS
