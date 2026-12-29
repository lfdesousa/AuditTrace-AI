"""IR-1 ADDENDUM-1 (B4, S4, S8) -- what the RENDERED chart grants, binds and routes.

Read from ``helm template`` output, never from template text: the bucket policies inside the
bucket-init Job, the realm import, the scope-binding Job and the AMQP topology Job.
Controls are green today by design.
"""

from __future__ import annotations

import fnmatch
import json
import re
from functools import cache
from typing import Any

import pytest

from tests._chart_cells import render_cell

CELL = "c0-defaults"
SHARED, PRIVATE = "memory-shared", "memory-private"
ARN = "arn:aws:s3:::"
UPLOAD, CORPUS_IMAGE, CORPUS_PEER = "memory:upload:write", "memory:corpus:images:write", "memory:corpus:semantic:write"
CONSOLE, RESTRICTED = "audittrace-librechat", "audittrace-restricted"
IMAGE_QUEUE, IMAGE_KEY = "audittrace.scan.image.requests", "scan.image.requested"
GET, PUT, DELETE = "s3:GetObject", "s3:PutObject", "s3:DeleteObject"
IMAGE_GRANTS = {
    "content_control": {("Allow", PUT, f"{ARN}{SHARED}/images-staging/*")},
    "audittrace_app": {("Allow", GET, f"{ARN}{SHARED}/images-staging/*"), ("Allow", DELETE, f"{ARN}{SHARED}/images-staging/*"),
                       ("Allow", GET, f"{ARN}{SHARED}/images/*"), ("Allow", PUT, f"{ARN}{SHARED}/images/*"), ("Allow", DELETE, f"{ARN}{SHARED}/images/*")},
}


def _job_script(suffix: str) -> str:
    (job,) = [d for d in render_cell(CELL) if d.get("kind") == "Job" and d["metadata"]["name"].endswith(suffix)]
    container = job["spec"]["template"]["spec"]["containers"][0]
    return str((container.get("command") or container.get("args"))[-1])


@cache
def _triples(name: str) -> frozenset[tuple[str, str, str]]:
    found = re.search(rf"cat >/tmp/{name}\.json <<JSON\n(.*?)\n[ \t]*JSON\n", _job_script("minio-bucket-init"), re.S)
    assert found, f"no {name} policy in the rendered bucket-init Job"
    policy = json.loads(found.group(1).replace("${SHARED_BUCKET}", SHARED).replace("${PRIVATE_BUCKET}", PRIVATE))
    out = set()
    for statement in policy["Statement"]:
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        resources = statement["Resource"] if isinstance(statement["Resource"], list) else [statement["Resource"]]
        out |= {(statement["Effect"], a, r) for a in actions for r in resources}
    return frozenset(out)


def _allowed(name: str, action: str, key: str, bucket: str = SHARED) -> bool:
    hits = {e for e, a, r in _triples(name) if fnmatch.fnmatchcase(action, a) and fnmatch.fnmatchcase(f"{ARN}{bucket}/{key}", r)}
    return "Allow" in hits and "Deny" not in hits


class TestBucketPolicies:
    @pytest.mark.parametrize(("who", "action", "key", "expected"), [
        ("content_control", PUT, "episodic/papers/a.pdf", True), ("content_control", GET, "quarantine/u/s/original", True),
        ("audittrace_app", PUT, "quarantine/u/s/original", True), ("audittrace_app", GET, "quarantine/u/s/original", False),
    ])
    def test_control_the_policies_at_the_pin(self, who: str, action: str, key: str, expected: bool) -> None:
        assert _allowed(who, action, key) is expected

    @pytest.mark.parametrize("who", sorted(IMAGE_GRANTS))
    def test_the_image_grants_are_exactly_these(self, who: str) -> None:
        assert {t for t in _triples(who) if "/images" in t[2]} == IMAGE_GRANTS[who]

    @pytest.mark.parametrize(("who", "action", "key", "expected"), [
        ("content_control", PUT, "images-staging/s/clean", True), ("content_control", PUT, "images/x/clean.png", False),
        ("content_control", PUT, "policy/image-sources/sources.json", False), ("content_control", PUT, "quarantine/u/s/original", False),
        ("content_control", PUT, "procedural/a.md", False), ("content_control", GET, "images-staging/s/clean", False),
        ("audittrace_app", GET, "images-staging/s/clean", True), ("audittrace_app", DELETE, "images-staging/s/clean", True),
        ("audittrace_app", PUT, "images-staging/s/clean", False), ("audittrace_app", PUT, "images/x/clean.png", True),
        ("audittrace_app", GET, "images/x/clean.png", True), ("audittrace_app", DELETE, "images/x/clean.png", True),
        ("audittrace_app", GET, "quarantine/u/s/original", False), ("audittrace_app", DELETE, "quarantine/u/s/original", False),
    ])
    def test_who_may_do_what_to_an_image_object(self, who: str, action: str, key: str, expected: bool) -> None:
        assert _triples(who) & IMAGE_GRANTS[who], "the image grants are not rendered"
        assert _allowed(who, action, key) is expected


    @pytest.mark.parametrize(("action", "key"), [(GET, "policy/image-ingest/policy.json"), (PUT, "policy/image-ingest/policy.json"), (GET, "policy/image-sources/sources.json")])
    def test_the_server_can_use_its_image_policy_files_with_web_search_off(self, action: str, key: str) -> None:
        assert _allowed("audittrace_app", action, key) is True

    @pytest.mark.parametrize(("who", "action", "key"), [("audittrace_app", PUT, "policy/image-sources/sources.json"), ("content_control", GET, "policy/image-ingest/policy.json"), ("content_control", PUT, "policy/image-ingest/policy.json")])
    def test_control_nobody_else_touches_the_image_policy_files(self, who: str, action: str, key: str) -> None:
        assert _allowed(who, action, key) is False


@cache
def _realm() -> dict[str, Any]:
    (config,) = [d for d in render_cell(CELL) if d.get("kind") == "ConfigMap" and d["metadata"]["name"].endswith("keycloak-realm")]
    return dict(json.loads(config["data"]["realm.json"]))


def _holders(realm: dict[str, Any], scope: str, kind: str) -> list[str]:
    return sorted(c["clientId"] for c in realm["clients"] if scope in (c.get(f"{kind}ClientScopes") or []))


def _arrays() -> dict[str, list[str]]:
    script = next(
        d["data"]["ensure-memory-scopes.sh"] for d in render_cell(CELL) if d.get("kind") == "ConfigMap" and d["metadata"]["name"].endswith("memory-scopes-script"))
    return {m.group(1): re.findall(r'"([^"]+)"', m.group(2)) for m in re.finditer(r"^([A-Z_0-9]+)=\(\n(.*?)^\)", script, re.S | re.M)} | {"__script__": [script]}


class TestRealmHolders:
    def test_control_the_corpus_write_scopes_have_one_holder_today(self) -> None:
        assert _holders(_realm(), CORPUS_PEER, "optional") + _holders(_realm(), CORPUS_PEER, "default") == ["admin-client"]

    def test_control_the_console_client_is_this_one(self) -> None:
        (console,) = [c for c in _realm()["clients"] if c["clientId"] == CONSOLE]
        assert console["name"].startswith("AuditTrace LibreChat Console")

    def test_the_upload_scope_is_held_by_the_console_client_only(self) -> None:
        assert (_holders(_realm(), UPLOAD, "optional"), _holders(_realm(), UPLOAD, "default")) == ([CONSOLE], [])

    def test_the_corpus_image_scope_has_the_holders_of_its_peers(self) -> None:
        declared = [s["name"] for s in _realm()["clientScopes"]]
        assert CORPUS_IMAGE in declared
        # ruling 2026-12-29: the image scope is also offered (role-gated) to the device client
        peer = _holders(_realm(), CORPUS_PEER, "optional")
        assert _holders(_realm(), CORPUS_IMAGE, "optional") == sorted([*peer, "audittrace-opencode"])
        assert _holders(_realm(), CORPUS_IMAGE, "default") == _holders(_realm(), CORPUS_PEER, "default")

    def test_the_restricted_and_console_clients_hold_no_corpus_image_scope(self) -> None:
        assert CORPUS_IMAGE in [s["name"] for s in _realm()["clientScopes"]]
        held = {c["clientId"]: set(c.get("defaultClientScopes") or []) | set(c.get("optionalClientScopes") or []) for c in _realm()["clients"]}
        assert CORPUS_IMAGE not in held[RESTRICTED] | held[CONSOLE] and UPLOAD not in held[RESTRICTED]

    def test_the_binding_job_binds_the_same_holders_on_an_existing_realm(self) -> None:
        arrays = _arrays()
        script = arrays.pop("__script__")[0]
        assert sorted(k for k, v in arrays.items() if UPLOAD in v) == ["MEMORY_UPLOAD_WRITE_SCOPES"]
        assert arrays["MEMORY_UPLOAD_WRITE_SCOPES"] == [UPLOAD]
        assert re.search(r'for SCOPE in "\$\{MEMORY_UPLOAD_WRITE_SCOPES\[@\]\}"; do\n\s*bind_scope "audittrace-librechat" "\$\{SCOPE\}" "optional"\n', script)
        device = "CORPUS_IMAGE_OPENCODE_OPTIONAL_SCOPES"
        assert sorted(k for k, v in arrays.items() if CORPUS_IMAGE in v) == [device, "CORPUS_SCOPES", "CURATOR_OPTIONAL_SCOPES"]
        assert sorted(k for k, v in arrays.items() if "memory:corpus:images:read" in v) == [device, "CORPUS_SCOPES", "CURATOR_DEFAULT_SCOPES"]


def _topic_matches(pattern: str, key: str) -> bool:
    words, parts = pattern.split("."), key.split(".")
    if "#" in words:
        return True
    return len(words) == len(parts) and all(w in ("*", p) for w, p in zip(words, parts, strict=True))


class TestImageQueue:
    def test_control_the_document_binding_never_takes_an_image_message(self) -> None:
        script = _job_script("rabbitmq-topology")
        (pattern,) = re.findall(r'bind audittrace\.scan\s+audittrace\.scan\.requests\s+"([^"]+)"', script)
        assert pattern == "scan.request.*" and _topic_matches(pattern, "scan.request.new") and not _topic_matches(pattern, IMAGE_KEY)

    def test_the_image_queue_is_declared_and_bound(self) -> None:
        script = _job_script("rabbitmq-topology")
        assert f'put "/api/queues/${{VHOST}}/{IMAGE_QUEUE}"' in script
        assert re.findall(rf'bind audittrace\.scan\s+{re.escape(IMAGE_QUEUE)}\s+"([^"]+)"', script) == [IMAGE_KEY]

    def test_content_control_may_read_both_request_queues_and_nothing_else(self) -> None:
        (read,) = re.findall(r'"read":"([^"]+)"', _job_script("rabbitmq-topology"))
        pattern = re.compile(read.replace("\\\\", "\\"))
        names = ["audittrace.scan.requests", IMAGE_QUEUE, "audittrace.scan.verdicts", "audittrace.scan.audit", "audittrace.scan.requests.dlq", "audittrace.scan.image.requests.dlq"]
        assert [n for n in names if pattern.search(n)] == ["audittrace.scan.requests", IMAGE_QUEUE]

    def test_the_memory_server_is_told_the_image_route(self) -> None:
        (deployment,) = [d for d in render_cell(CELL) if d.get("kind") == "Deployment" and d["metadata"]["name"] == "audittrace-memory-server"]
        env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        assert (env.get("AUDITTRACE_SCAN_IMAGE_ROUTING_KEY"), env.get("AUDITTRACE_SCAN_IMAGE_QUEUE")) == (IMAGE_KEY, IMAGE_QUEUE)
