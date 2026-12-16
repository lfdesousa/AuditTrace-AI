"""Every subPath-mounted ConfigMap/Secret has a pod checksum, or a reasoned exemption.

A ConfigMap or Secret mounted with ``subPath`` is never refreshed by the kubelet in a running pod,
so a config-only change updates the object and leaves the old pod serving the old file (the #510
rc1b defect on the webui). A pod-template annotation that is a checksum of the RENDERED source makes
Helm roll the workload. This test discovers the mounts from ``helm template`` output over a closed
set of cells, so a new unannotated subPath mount anywhere turns it red.

For each (workload, source) pair the test makes ONE template-text-only edit to the template that
renders the source (a comment line, no value change) and requires a ``checksum/`` annotation on that
workload's pod template to move. That is what the rc1b defect needed: a config text change, not a
values change. Falsifiability: a values-only hash, a hash of the wrong template, a dropped annotation
and an unreasoned exemption each fail a test below.

Measured 2026-12-16 at 811339be over the five grid cells: three ConfigMap-sourced subPath mounts
(keycloak realm.json, librechat.yaml, ca.crt twice); the subchart (postgresql, rabbitmq, redis)
subPath mounts are emptyDir volumes and are not config sources.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest
import yaml

from tests.test_chart_rendering import _LINT_SECRETS, CHART_DIR

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not on PATH: chart-rendering tests need it",
)

_WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
_SOURCE_HEADER = re.compile(r"^---\n# Source: (?P<path>\S+)\n", re.MULTILINE)
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")

# The grid cells of the CODE-INDEX helm reader, plus an everything-on cell so a workload that only
# renders behind a feature flag (the webui, once merged) is still scanned.
CELLS: dict[str, tuple[str, ...]] = {
    "c0-defaults": ("vault.enabled=false",),
    "c1-vault": ("vault.enabled=true",),
    "c2-vault-nopg": ("vault.enabled=true", "postgresql.enabled=false"),
    "c3-vault-nomanagerole": (
        "vault.enabled=true",
        "memoryServer.summariser.manageRole=false",
    ),
    "c4-vault-console": ("vault.enabled=true", "console.enabled=true"),
    "c5-all-on": (
        "vault.enabled=true",
        "console.enabled=true",
        "webui.enabled=true",
        "webui.publicOrigin=https://front.example.test",
    ),
}

# (workload, source object) pairs that are deliberately NOT checksummed. Each needs a reason.
EXEMPT: dict[tuple[str, str], str] = {
    ("audittrace-keycloak", "audittrace-keycloak-realm"): (
        "kc.sh start-dev --import-realm imports only a FRESH realm and logs "
        "\"Realm 'audittrace' already exists. Import skipped\" on every restart "
        "(measured on the live pod, 84 restarts, strategy IGNORE_EXISTING); a changed "
        "realm.json is applied by the ensure-memory-scopes Job reconcile steps, so a pod "
        "roll would restart auth for no effect"
    ),
}


def _helm_template(chart: Path, sets: tuple[str, ...]) -> str:
    cmd = ["helm", "template", "audittrace", str(chart), "-n", "audittrace"]
    cmd += _LINT_SECRETS
    for item in sets:
        cmd += ["--set", item]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _documents(rendered: str) -> Iterator[tuple[str, dict]]:
    """Yield (template path, manifest) for each rendered document."""
    headers = list(_SOURCE_HEADER.finditer(rendered))
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(rendered)
        manifest = yaml.safe_load(rendered[header.end() : end])
        if isinstance(manifest, dict):
            yield header.group("path"), manifest


def _pod_template(workload: dict) -> dict:
    spec = workload["spec"]
    if workload["kind"] == "CronJob":
        return spec["jobTemplate"]["spec"]["template"]
    return spec["template"]


def _volume_sources(volume: dict) -> set[str]:
    """Names of the ConfigMaps/Secrets a pod volume reads (emptyDir and the like: none)."""
    names: set[str] = set()
    if "configMap" in volume:
        names.add(volume["configMap"]["name"])
    if "secret" in volume:
        names.add(volume["secret"]["secretName"])
    for source in volume.get("projected", {}).get("sources", []):
        for key, field in (("configMap", "name"), ("secret", "name")):
            if key in source:
                names.add(source[key][field])
    return names


def subpath_config_mounts(manifest: dict) -> set[tuple[str, str]]:
    """(workload name, source object name) for every subPath mount of a ConfigMap or Secret."""
    if manifest.get("kind") not in _WORKLOADS:
        return set()
    pod = _pod_template(manifest)["spec"]
    volumes = {volume["name"]: volume for volume in pod.get("volumes", [])}
    found: set[tuple[str, str]] = set()
    for container in [*pod.get("containers", []), *pod.get("initContainers", [])]:
        for mount in container.get("volumeMounts", []):
            if "subPath" not in mount and "subPathExpr" not in mount:
                continue
            for source in _volume_sources(volumes.get(mount["name"], {})):
                found.add((manifest["metadata"]["name"], source))
    return found


def _checksums(manifest: dict) -> dict[str, str]:
    annotations = _pod_template(manifest)["metadata"].get("annotations") or {}
    return {k: v for k, v in annotations.items() if k.startswith("checksum/")}


@cache
def _cell(name: str) -> tuple[tuple[str, dict], ...]:
    return tuple(_documents(_helm_template(CHART_DIR, CELLS[name])))


def _mounts_by_cell() -> dict[str, set[tuple[str, str]]]:
    return {
        name: {pair for _, doc in _cell(name) for pair in subpath_config_mounts(doc)}
        for name in CELLS
    }


def _first_cell_of(pair: tuple[str, str]) -> str:
    return next(name for name, pairs in _mounts_by_cell().items() if pair in pairs)


def _checked_pairs() -> list[tuple[str, str]]:
    seen = set().union(*_mounts_by_cell().values())
    return sorted(pair for pair in seen if pair not in EXEMPT)


def test_the_scan_sees_the_known_mounts_in_every_cell_set() -> None:
    """The scan itself is not vacuous: the measured mounts are found, emptyDir mounts are not."""
    seen = set().union(*_mounts_by_cell().values())
    assert {
        ("audittrace-librechat", "audittrace-librechat-yaml"),
        ("audittrace-librechat", "audittrace-librechat-ca-trust"),
        ("audittrace-keycloak", "audittrace-keycloak-realm"),
    } <= seen
    assert not any("postgresql" in workload for workload, _ in seen)


def test_the_discovery_ignores_emptydir_and_plain_mounts() -> None:
    """A subPath mount of an emptyDir, and a ConfigMap mount without subPath, are not config sources."""
    deployment = {
        "kind": "Deployment",
        "metadata": {"name": "w"},
        "spec": {
            "template": {
                "metadata": {},
                "spec": {
                    "containers": [
                        {
                            "name": "c",
                            "volumeMounts": [
                                {"name": "scratch", "mountPath": "/a", "subPath": "x"},
                                {"name": "cfg-whole", "mountPath": "/b"},
                                {"name": "cfg-file", "mountPath": "/c", "subPath": "f"},
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": "scratch", "emptyDir": {}},
                        {"name": "cfg-whole", "configMap": {"name": "whole"}},
                        {"name": "cfg-file", "secret": {"secretName": "filed"}},
                    ],
                },
            }
        },
    }
    assert subpath_config_mounts(deployment) == {("w", "filed")}


def test_every_exemption_has_a_reason_and_is_still_live() -> None:
    """An exemption is a reasoned, current decision: a blank reason or a stale pair is red."""
    live = set().union(*_mounts_by_cell().values())
    for pair, reason in EXEMPT.items():
        assert len(reason.strip()) >= 40, f"exemption {pair} has no reason"
        assert pair in live, f"exemption {pair} no longer matches any subPath mount"


def test_every_unexempted_subpath_mount_has_a_checksum_annotation() -> None:
    """Closed set: a subPath ConfigMap/Secret mount without a checksum/ annotation is red."""
    pairs = _checked_pairs()
    assert pairs, "the scan found no subPath config mounts to check"
    for workload_name, source in pairs:
        cell = _first_cell_of((workload_name, source))
        workload = next(
            doc
            for _, doc in _cell(cell)
            if doc.get("kind") in _WORKLOADS
            and doc["metadata"]["name"] == workload_name
        )
        sums = _checksums(workload)
        assert sums, (
            f"{workload_name} mounts {source} with subPath but has no checksum/"
        )
        assert all(_SHA256_HEX.match(v) for v in sums.values()), sums


def _edit_source_template(chart: Path, source: str, cell: str) -> str:
    """Add one comment line under ``data:`` of the template that renders ``source``."""
    template_path = next(
        path
        for path, doc in _cell(cell)
        if doc.get("kind") in {"ConfigMap", "Secret"}
        and doc["metadata"]["name"] == source
    )
    relative = template_path.split("/", 1)[1]  # drop the "audittrace/" chart prefix
    target = chart / relative
    original = target.read_text()
    anchor = re.search(r"^(data|stringData):\n", original, re.MULTILINE)
    assert anchor, f"{relative} has no top-level data:/stringData: to edit"
    marker = "  # text-only edit (no value change)\n"
    target.write_text(original[: anchor.end()] + marker + original[anchor.end() :])
    return marker.strip()


def _workload(docs: Iterator[tuple[str, dict]], name: str) -> dict:
    return next(
        doc
        for _, doc in docs
        if doc.get("kind") in _WORKLOADS and doc["metadata"]["name"] == name
    )


def test_a_template_text_only_edit_moves_the_workloads_checksum(
    tmp_path: Path,
) -> None:
    """One comment line in each source's template text must change a checksum/ annotation.

    A checksum of values only, of a different template, or none at all leaves the pod template
    equal here, and the pod would keep serving the old file (the rc1b defect). Each pair is edited
    on its own, so one annotation covering the wrong source cannot hide behind another.
    """
    pairs = _checked_pairs()
    assert pairs, "the scan found no subPath config mounts to check"
    for index, pair in enumerate(pairs):
        workload_name, source = pair
        cell = _first_cell_of(pair)
        edited = tmp_path / f"chart-{index}"
        shutil.copytree(CHART_DIR, edited, symlinks=True)
        marker = _edit_source_template(edited, source, cell)
        rendered = _helm_template(edited, CELLS[cell])
        assert marker in rendered, f"the edit to {source} did not reach the render"
        before = _checksums(_workload(iter(_cell(cell)), workload_name))
        after = _checksums(_workload(_documents(rendered), workload_name))
        assert before != after, (
            f"a template-text-only change to {source} would not roll {workload_name}"
        )
