"""The webui pod rolls when its nginx config changes (#510, live defect on rc1b rev 341).

The nginx ConfigMap is mounted with ``subPath``, which the kubelet never refreshes in a running
pod, so a config-only change (the ``/curator/`` 500 fix) updated the ConfigMap and left the old pod
serving the old config. A pod-template annotation that is a checksum of the rendered ConfigMap makes
Helm roll the Deployment. Both tests render the chart; neither needs Docker.

Falsifiability: without ``checksum/nginx`` the first test sees equal annotations for two different
configs and the second sees a subPath-mounted ConfigMap with no checksum.
"""

from __future__ import annotations

from tests.test_chart_rendering import _find_workload, _render

ORIGIN = "https://front.example.test"
BASE = [
    "--set",
    "webui.enabled=true",
    "--set",
    f"webui.publicOrigin={ORIGIN}",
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
