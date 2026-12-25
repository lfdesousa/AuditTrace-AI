"""The webui pod rolls when its nginx config changes (#510, live defect on rc1b rev 341).

The nginx ConfigMap is mounted with ``subPath``, which the kubelet never refreshes in a running
pod, so a config-only change (the ``/curator/`` 500 fix) updated the ConfigMap and left the old pod
serving the old config. A pod-template annotation that is a checksum of the rendered ConfigMap makes
Helm roll the Deployment. Both tests render the chart; neither needs Docker.

A template-text-only edit (no value change) must also roll the pod: that is exactly the rc1b defect
(the ``alias`` -> ``root`` + ``try_files`` fix changed config text, not a value). The third test
renders a throwaway copy of the chart with one comment line added to ``configmap-nginx.yaml``.

Falsifiability: a values-only hash (``.Values.webui | toJson | sha256sum``) passes the first two tests
and fails the third; without ``checksum/nginx`` the first test sees equal annotations for two different
configs and the second sees a subPath-mounted ConfigMap with no checksum.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from tests.test_chart_rendering import (
    _LINT_SECRETS,
    CHART_DIR,
    _docs,
    _find_workload,
    _render,
)

ORIGIN = "https://front.example.test"
BASE = [
    "--set",
    "webui.enabled=true",
    "--set",
    f"webui.publicOrigin={ORIGIN}",
    "--set",
    f"keycloak.hostnameUrl={ORIGIN}",
    "--set",
    "console.enabled=true",
]


def _render_webui(*extra: str) -> tuple[dict, dict]:
    rendered = _render([*BASE, *extra])
    deployment = _find_workload(rendered, "Deployment", "audittrace-webui")
    nginx = _find_workload(rendered, "ConfigMap", "audittrace-webui-nginx")
    return deployment, nginx


def _annotations(deployment: dict) -> dict[str, str]:
    return dict(deployment["spec"]["template"]["metadata"]["annotations"])


def test_a_changed_nginx_config_changes_the_pod_template() -> None:
    """Same page, same CSP, different nginx config (the listen port): the pod template must differ."""
    dep_a, conf_a = _render_webui()
    dep_b, conf_b = _render_webui("--set", "webui.port=8081")
    assert conf_a["data"]["default.conf"] != conf_b["data"]["default.conf"]
    assert _annotations(dep_a) != _annotations(dep_b), (
        "a config-only change would not roll the webui pod"
    )
    assert (
        _annotations(dep_a)["checksum/nginx"] != _annotations(dep_b)["checksum/nginx"]
    )


def test_every_subpath_mounted_configmap_has_a_checksum_annotation() -> None:
    """subPath mounts never refresh: each must be covered by a ``checksum/<role>`` annotation."""
    deployment, _ = _render_webui()
    pod = deployment["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    covered = {"audittrace-webui-nginx": "checksum/nginx"}
    sub_path_maps = {
        volumes[m["name"]]["configMap"]["name"]
        for m in container["volumeMounts"]
        if "subPath" in m
    }
    assert sub_path_maps == set(covered), (
        f"unexpected subPath ConfigMaps: {sub_path_maps}"
    )
    annotations = _annotations(deployment)
    for annotation in covered.values():
        assert len(annotations[annotation]) == 64
    again, _ = _render_webui()
    assert _annotations(again)["checksum/nginx"] == annotations["checksum/nginx"], (
        "the checksum must be a pure function of the render"
    )


def _render_chart_at(chart: Path) -> tuple[dict, dict]:
    """``helm template`` the chart at ``chart`` with the same flags as ``_render``."""
    result = subprocess.run(
        [
            "helm",
            "template",
            "audittrace",
            str(chart),
            "-n",
            "audittrace",
            *_LINT_SECRETS,
            *BASE,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    docs = _docs(result.stdout)
    pick = {
        (d["kind"], d["metadata"]["name"]): d
        for d in docs
        if d.get("kind") in {"Deployment", "ConfigMap"}
    }
    return (
        pick[("Deployment", "audittrace-webui")],
        pick[("ConfigMap", "audittrace-webui-nginx")],
    )


def test_a_template_text_only_edit_changes_the_pod_template(tmp_path: Path) -> None:
    """Same values, same page, same CSP; one added comment line in the nginx template text.

    A checksum that hashes values (or anything but the rendered template) stays equal here and the
    pod would keep serving the old config, as on rc1b.
    """
    edited = tmp_path / "chart"
    shutil.copytree(CHART_DIR, edited, symlinks=True)
    template = edited / "templates" / "webui" / "configmap-nginx.yaml"
    original = template.read_text()
    anchor = "        server_tokens off;\n"
    assert original.count(anchor) == 1
    template.write_text(original.replace(anchor, anchor + "        # text-only edit\n"))

    before_dep, before_conf = _render_chart_at(CHART_DIR)
    after_dep, after_conf = _render_chart_at(edited)
    assert "# text-only edit" in after_conf["data"]["default.conf"]
    assert before_conf["data"]["default.conf"] != after_conf["data"]["default.conf"]
    assert (
        _annotations(before_dep)["checksum/nginx"]
        != _annotations(after_dep)["checksum/nginx"]
    ), "a template-text-only config change would not roll the webui pod"
