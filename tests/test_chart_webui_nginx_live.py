"""The hosted curator page, served by the REAL pinned nginx (SPEC webui corpus curator R5).

Destination: ``tests/test_chart_webui_nginx_live.py``. Defect (live, rc1 laptop, 2026-12-16): the
rendered ``location = /curator/ { alias <file>; }`` answered HTTP 500 because the request URI ends
in ``/``, so nginx's index module appended ``index.html`` to the aliased FILE path
(``.../index.htmlindex.html is not a directory``). The text tests in
``tests/test_chart_webui_curator.py`` read the config as a string and cannot see that; only a
running nginx can. This file renders the chart, runs the SAME digest-pinned image the pod runs
(``tests/_nginx_ephemeral.py``: uid 101, read-only root, mounts read-only, loopback port only) over
the rendered config and the rendered page, and asks it over HTTP.

CI placement: an ordinary test in the ``test`` job (``scripts/ci/run-tests.sh``), exactly like the
Redis ACL chart tests (``tests/_redis_ephemeral.py``): the hosted runner has Docker. Docker or the
image being unavailable is an error, never a skip (zero-skip policy).

Falsifiability: with the pre-fix ``alias`` location, ``test_page_is_served`` fails with status 500.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._nginx_ephemeral import RUN_AS_USER, Reply, ephemeral_nginx, get
from tests.test_chart_rendering import _find_workload, _render

REPO = Path(__file__).resolve().parents[1]
ORIGIN = "https://front.example.test"
ON = [
    "--set",
    "webui.enabled=true",
    "--set",
    f"webui.publicOrigin={ORIGIN}",
    "--set",
    f"keycloak.hostnameUrl={ORIGIN}",
    "--set",
    "console.enabled=true",
]
SECURITY_HEADERS = (
    "content-security-policy",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
    "cache-control",
)


@pytest.fixture(scope="module")
def rendered() -> str:
    return _render(ON)


@pytest.fixture(scope="module")
def conf(rendered: str) -> str:
    return str(
        _find_workload(rendered, "ConfigMap", "audittrace-webui-nginx")["data"][
            "default.conf"
        ]
    )


@pytest.fixture(scope="module")
def pod(rendered: str) -> dict:
    deployment = _find_workload(rendered, "Deployment", "audittrace-webui")
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return dict(container)


def test_helper_runs_as_the_pods_uid(pod: dict) -> None:
    """The helper's uid is the rendered pod's: a chart change of ``runAsUser`` reddens here."""
    assert str(pod["securityContext"]["runAsUser"]) == RUN_AS_USER


@pytest.fixture(scope="module")
def port(rendered: str, conf: str, pod: dict) -> Iterator[int]:
    page = _find_workload(rendered, "ConfigMap", "audittrace-webui-page")["data"][
        "index.html"
    ]
    with ephemeral_nginx(
        pod["image"],
        conf,
        page.encode(),
        pod["ports"][0]["containerPort"],
        "audittrace-test-webui-nginx-",
    ) as live:
        yield live


def _assert_hardened(reply: Reply, conf: str) -> None:
    """Every answer, the 404s included, carries the five headers, CSP equal to the rendered one."""
    for header in SECURITY_HEADERS:
        assert header in reply.headers, f"{header} missing on HTTP {reply.status}"
    (csp,) = re.findall(r'add_header Content-Security-Policy "([^"]+)" always;', conf)
    assert reply.headers["content-security-policy"] == csp
    assert reply.headers["x-frame-options"] == "DENY"
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["referrer-policy"] == "no-referrer"
    assert reply.headers["cache-control"] == "no-store"


def test_page_is_served(port: int, conf: str) -> None:
    """The one route that matters: GET /curator/ is 200 text/html, the page byte for byte."""
    reply = get(port, "/curator/")
    assert reply.status == 200, reply.body[:200]
    assert reply.headers["content-type"].startswith("text/html")
    assert "utf-8" in reply.headers["content-type"].lower()
    assert reply.body == (REPO / "webui" / "index.html").read_bytes()
    _assert_hardened(reply, conf)


def test_health_probe_answers(port: int) -> None:
    reply = get(port, "/healthz")
    assert (reply.status, reply.body) == (200, b"ok")


@pytest.mark.parametrize(
    "path", ["/curator", "/other", "/index.html", "/curator/x", "/curator/index.html"]
)
def test_nothing_else_is_served(port: int, conf: str, path: str) -> None:
    """Deny-all default: only /curator/ and /healthz answer; everything else is 404 with headers."""
    reply = get(port, path)
    assert reply.status == 404, f"{path} answered {reply.status}"
    assert b"<script" not in reply.body, f"{path} leaked the page"
    _assert_hardened(reply, conf)
