"""Probe 1 (pods-ready) derives the components it expects from the live release.

Defects closed: the verifier required MinIO on every install, so an S3-backend
release could never certify; and it never looked at the console, so a console
with no Ready pod certified. The rule is read-only and fail-closed: any doubt
keeps a component required.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.deploy import verify
from scripts.deploy.verify import COMPONENT_SELECTORS, FAIL, PASS, VerifyRunner
from tests.test_deploy_verify import _cfg, _pod, _pods_json, _proc

NOT_FOUND = _proc(returncode=1, stderr="Error from server (NotFound): not found")
CONSOLE = {
    "librechat": ("app.kubernetes.io/component", "librechat"),
    "librechat-bff": ("app.kubernetes.io/component", "librechat-bff"),
    "librechat-mongodb": ("app.kubernetes.io/component", "librechat-mongodb"),
}
MEMORY_DEPLOYMENT = "audittrace-memory-server"


def _memory_doc(env: list[dict[str, Any]] | None, container: str = "memory-server"):
    spec: dict[str, Any] = {"name": container}
    if env is not None:
        spec["env"] = env
    return {"spec": {"template": {"spec": {"containers": [spec]}}}}


def _backend(value: str = "aws") -> list[dict[str, Any]]:
    return [{"name": "AUDITTRACE_OBJECT_STORAGE_BACKEND", "value": value}]


def _pods(*, without: tuple[str, ...] = (), console: bool = False):
    selectors = dict(COMPONENT_SELECTORS)
    if console:
        selectors.update(CONSOLE)
    return [
        _pod(f"audittrace-{comp}-0", labels={key: value})
        for comp, (key, value) in selectors.items()
        if comp not in without
    ]


def _cluster(
    pods,
    *,
    memory: Any = NOT_FOUND,
    console: dict[str, Any] | None = None,
):
    """``memory``: a CompletedProcess or a dict (Deployment document).
    ``console``: per component, ``True`` present / ``False`` NotFound /
    ``None`` unreadable (rc 1, not NotFound)."""
    states = {"librechat": False, "librechat-bff": False, "librechat-mongodb": False}
    states.update(console or {})

    def run(cmd):
        if "get" in cmd and ("deployment" in cmd or "statefulset" in cmd):
            name = cmd[cmd.index("get") + 2]
            if name == MEMORY_DEPLOYMENT:
                return (
                    memory
                    if not isinstance(memory, dict)
                    else _proc(0, json.dumps(memory))
                )
            for comp, state in states.items():
                if name == f"audittrace-{comp}":
                    if state is True:
                        return _proc(0, json.dumps({"kind": "Workload"}))
                    if state is False:
                        return NOT_FOUND
                    return _proc(returncode=1, stderr="Unable to connect")
            return NOT_FOUND
        return _pods_json(pods)

    return run


def _probe(tmp_path, monkeypatch, run):
    monkeypatch.setattr(verify, "_run", run)
    return VerifyRunner(_cfg(tmp_path)).probe_pods_ready()


class TestObjectStorageBackend:
    def test_aws_backend_drops_minio_and_passes_with_the_rest_ready(
        self, tmp_path, monkeypatch
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(_pods(without=("minio",)), memory=_memory_doc(_backend("aws"))),
        )
        assert res.status == PASS, res.detail
        assert f"all {len(COMPONENT_SELECTORS) - 1} expected components" in res.detail
        assert "minio" not in res.evidence["expected"]["components"]
        assert res.evidence["expected"]["object_storage_backend_aws"] is True

    def test_minio_backend_still_requires_minio(self, tmp_path, monkeypatch):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(_pods(without=("minio",)), memory=_memory_doc(_backend("minio"))),
        )
        assert res.status == FAIL and "minio" in res.detail

    def test_minio_backend_all_ready_passes_with_the_full_count(
        self, tmp_path, monkeypatch
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(_pods(), memory=_memory_doc(_backend("minio"))),
        )
        assert res.status == PASS
        assert f"all {len(COMPONENT_SELECTORS)} expected components" in res.detail

    @pytest.mark.parametrize(
        "memory",
        [
            pytest.param(NOT_FOUND, id="deployment-not-found"),
            pytest.param(_proc(1, stderr="Unable to connect"), id="read-fails"),
            pytest.param(_proc(0, "not json"), id="non-json"),
            pytest.param(_proc(0, "[]"), id="non-object"),
            pytest.param(_memory_doc(None), id="no-env"),
            pytest.param(_memory_doc([]), id="empty-env"),
            pytest.param(
                _memory_doc(
                    [
                        {
                            "name": "AUDITTRACE_OBJECT_STORAGE_BACKEND",
                            "valueFrom": {"configMapKeyRef": {"name": "c", "key": "k"}},
                        }
                    ]
                ),
                id="value-from",
            ),
            pytest.param(
                _memory_doc(_backend("aws") + _backend("aws")), id="two-entries"
            ),
            pytest.param(_memory_doc(_backend("AWS")), id="other-case"),
            pytest.param(_memory_doc(_backend("")), id="empty-value"),
            pytest.param(
                _memory_doc(_backend("aws"), container="sidecar"), id="other-container"
            ),
        ],
    )
    def test_any_doubt_keeps_minio_required(self, tmp_path, monkeypatch, memory):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(_pods(without=("minio",)), memory=memory),
        )
        assert res.status == FAIL and "minio" in res.detail
        assert res.evidence["expected"]["object_storage_backend_aws"] is False

    def test_dropping_minio_does_not_excuse_any_other_component(
        self, tmp_path, monkeypatch
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(
                _pods(without=("minio", "keycloak")),
                memory=_memory_doc(_backend("aws")),
            ),
        )
        assert res.status == FAIL
        assert "keycloak" in res.detail and "minio" not in res.detail


class TestConsoleComponents:
    def test_no_console_expects_none_of_it(self, tmp_path, monkeypatch):
        res = _probe(tmp_path, monkeypatch, _cluster(_pods(), console={}))
        assert res.status == PASS
        assert not set(CONSOLE) & set(res.evidence["expected"]["components"])

    def test_console_present_and_ready_passes_counting_the_three_extra(
        self, tmp_path, monkeypatch
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(
                _pods(console=True),
                console={
                    "librechat": True,
                    "librechat-bff": True,
                    "librechat-mongodb": True,
                },
            ),
        )
        assert res.status == PASS, res.detail
        assert f"all {len(COMPONENT_SELECTORS) + 3} expected components" in res.detail

    @pytest.mark.parametrize("missing", sorted(CONSOLE))
    def test_a_console_component_without_a_ready_pod_fails(
        self, tmp_path, monkeypatch, missing
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(
                _pods(without=(missing,), console=True),
                console={
                    "librechat": True,
                    "librechat-bff": True,
                    "librechat-mongodb": True,
                },
            ),
        )
        assert res.status == FAIL and missing in res.detail.split(": ", 1)[1].split(
            ", "
        )

    @pytest.mark.parametrize("present", sorted(CONSOLE))
    def test_one_console_workload_present_requires_the_others(
        self, tmp_path, monkeypatch, present
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(_pods(console=False), console={present: True}),
        )
        assert res.status == FAIL
        for other in set(CONSOLE) - {present}:
            assert other in res.detail

    @pytest.mark.parametrize("component", sorted(CONSOLE))
    def test_an_unreadable_console_workload_is_required_not_absent(
        self, tmp_path, monkeypatch, component
    ):
        res = _probe(
            tmp_path,
            monkeypatch,
            _cluster(_pods(console=False), console={component: None}),
        )
        assert res.status == FAIL and component in res.detail

    def test_the_reads_use_the_release_scoped_names_and_the_right_kinds(
        self, tmp_path, monkeypatch
    ):
        seen: list[list[str]] = []
        inner = _cluster(_pods())

        def spy(cmd):
            seen.append(list(cmd))
            return inner(cmd)

        _probe(tmp_path, monkeypatch, spy)
        reads = {(c[2], c[3]) for c in seen if c[1] == "get" and c[2] != "pods"}
        assert ("deployment", "audittrace-librechat") in reads
        assert ("deployment", "audittrace-librechat-bff") in reads
        assert ("statefulset", "audittrace-librechat-mongodb") in reads
        assert ("deployment", MEMORY_DEPLOYMENT) in reads
        assert all(c[0] == "kubectl" and c[1] in {"get"} for c in seen)
