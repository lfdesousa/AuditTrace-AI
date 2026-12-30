"""IR-1 ADDENDUM-6 (B1, S1) -- what the RENDERED store policy lets the memory server do.

B1: the request-limits policy file is readable and writable by the memory server in EVERY
cell, with web search off and on (the base chart grants ``policy/*`` only with web search).
S1: a staged (multipart) write under ``quarantine/`` can be aborted by the memory server,
and nothing else about the quarantine prefix moves (no read, no delete).
Read from ``helm template`` output, never from template text.
"""

from __future__ import annotations

import fnmatch
import json
import re
from functools import cache

import pytest

from tests._chart_cells import BASE_SET, CELLS, helm_template, render_cell

SHARED, PRIVATE, ARN = "memory-shared", "memory-private", "arn:aws:s3:::"
GET, PUT, DELETE, ABORT = (
    "s3:GetObject",
    "s3:PutObject",
    "s3:DeleteObject",
    "s3:AbortMultipartUpload",
)
LIMITS = "policy/request-limits/policy.json"
QUARANTINE = "quarantine/u/s/original"
WEB_SEARCH = (
    "webSearch.enabled=true",
    "webSearch.provider=api",
    "webSearch.api.host=api.search.example.invalid",
)
RENDERS = (*sorted(CELLS), "c1-vault+web-search", "c4-vault-console+web-search")


@cache
def _script(render: str) -> str:
    cell, _, extra = render.partition("+")
    docs = (
        helm_template((*BASE_SET, *CELLS[cell], *WEB_SEARCH))
        if extra
        else render_cell(cell)
    )
    (job,) = [
        d
        for d in docs
        if d.get("kind") == "Job"
        and d["metadata"]["name"].endswith("minio-bucket-init")
    ]
    container = job["spec"]["template"]["spec"]["containers"][0]
    return str((container.get("command") or container.get("args"))[-1])


@cache
def _triples(render: str, name: str) -> frozenset[tuple[str, str, str]]:
    found = re.search(
        rf"cat >/tmp/{name}\.json <<JSON\n(.*?)\n[ \t]*JSON\n", _script(render), re.S
    )
    assert found, f"no {name} policy in the rendered bucket-init Job of {render}"
    policy = json.loads(
        found.group(1)
        .replace("${SHARED_BUCKET}", SHARED)
        .replace("${PRIVATE_BUCKET}", PRIVATE)
    )
    out = set()
    for statement in policy["Statement"]:
        out |= {
            (statement["Effect"], a, r)
            for a in statement["Action"]
            for r in statement["Resource"]
        }
    return frozenset(out)


def _allowed(render: str, name: str, action: str, key: str) -> bool:
    hits = {
        e
        for e, a, r in _triples(render, name)
        if fnmatch.fnmatchcase(action, a)
        and fnmatch.fnmatchcase(f"{ARN}{SHARED}/{key}", r)
    }
    return "Allow" in hits and "Deny" not in hits


@pytest.mark.parametrize("render", RENDERS)
class TestTheRequestLimitsPolicyFile:
    @pytest.mark.parametrize("action", [GET, PUT])
    def test_the_memory_server_reads_and_writes_it(
        self, render: str, action: str
    ) -> None:
        assert _allowed(render, "audittrace_app", action, LIMITS) is True

    def test_the_grant_is_its_own_statement_not_web_search(self, render: str) -> None:
        own = {
            (e, a)
            for e, a, r in _triples(render, "audittrace_app")
            if r == f"{ARN}{SHARED}/policy/request-limits/*"
        }
        assert own == {("Allow", GET), ("Allow", PUT)}

    @pytest.mark.parametrize("action", [GET, PUT, DELETE])
    def test_the_scanner_never_touches_it(self, render: str, action: str) -> None:
        assert _allowed(render, "content_control", action, LIMITS) is False

    def test_control_the_image_ingest_policy_file_is_granted(self, render: str) -> None:
        assert (
            _allowed(render, "audittrace_app", GET, "policy/image-ingest/policy.json")
            is True
        )


@pytest.mark.parametrize("render", RENDERS)
class TestAStagedWriteCanBeAborted:
    def test_the_memory_server_may_abort_a_multipart_upload_in_quarantine(
        self, render: str
    ) -> None:
        assert _allowed(render, "audittrace_app", ABORT, QUARANTINE) is True

    def test_the_quarantine_grants_are_exactly_these(self, render: str) -> None:
        own = {
            (e, a)
            for e, a, r in _triples(render, "audittrace_app")
            if r == f"{ARN}{SHARED}/quarantine/*"
        }
        assert own == {
            ("Allow", PUT),
            ("Allow", ABORT),
            ("Deny", GET),
            ("Deny", DELETE),
        }

    @pytest.mark.parametrize(
        ("action", "expected"), [(PUT, True), (GET, False), (DELETE, False)]
    )
    def test_control_it_still_cannot_read_or_delete_there(
        self, render: str, action: str, expected: bool
    ) -> None:
        assert _allowed(render, "audittrace_app", action, QUARANTINE) is expected

    def test_it_may_abort_nowhere_else(self, render: str) -> None:
        elsewhere = {
            r
            for e, a, r in _triples(render, "audittrace_app")
            if a == ABORT and e == "Allow"
        }
        assert elsewhere == {f"{ARN}{SHARED}/quarantine/*"}


# --- gate A1 and the ADDENDUM-5 [P] chart guard: who reads the limits in the mesh -------------------

EFFECTIVE, REFUSALS = "/system/request-limits/effective", "/interactions/refusals"
GATEWAY = "cluster.local/ns/istio-system/sa/istio-ingressgateway-service-account"
CONSOLE = ("c4-vault-console", "c4-vault-console+web-search")


@cache
def _docs(render: str) -> tuple[dict, ...]:
    cell, _, extra = render.partition("+")
    return tuple(
        helm_template((*BASE_SET, *CELLS[cell], *WEB_SEARCH))
        if extra
        else render_cell(cell)
    )


def _memory_rules(render: str) -> list[dict]:
    (policy,) = [
        d
        for d in _docs(render)
        if d.get("kind") == "AuthorizationPolicy"
        and d["metadata"]["name"].endswith("-allow-memory")
    ]
    assert policy["spec"]["action"] == "ALLOW"
    return list(policy["spec"]["rules"])


def _memory_env(render: str) -> dict[str, str]:
    (deployment,) = [
        d
        for d in _docs(render)
        if d.get("kind") == "Deployment"
        and d["metadata"]["name"].endswith("memory-server")
    ]
    return {
        e["name"]: e.get("value", "")
        for e in deployment["spec"]["template"]["spec"]["containers"][0].get("env", [])
    }


def _bff_principal(render: str) -> str:
    """The BFF's mesh identity: the one principal of the refusals rule, which must name the
    ServiceAccount the BFF Deployment runs as (an identity pin on a rule that exists on base)."""
    (bff,) = [
        d
        for d in _docs(render)
        if d.get("kind") == "Deployment"
        and d["metadata"]["name"].endswith("librechat-bff")
    ]
    account = bff["spec"]["template"]["spec"]["serviceAccountName"]
    (refusals,) = [
        rule
        for rule in _memory_rules(render)
        if any(
            REFUSALS in operation.get("paths", []) for operation in _operations(rule)
        )
    ]
    (principal,) = _principals(refusals)
    assert principal.startswith("cluster.local/ns/") and principal.endswith(
        f"/sa/{account}"
    )
    return principal


def _principals(rule: dict) -> list[str]:
    return [p for source in rule["from"] for p in source["source"]["principals"]]


def _operations(rule: dict) -> list[dict]:
    return [to["operation"] for to in rule["to"]]


@pytest.mark.parametrize("render", CONSOLE)
class TestTheBffAloneReadsTheLimitsInTheMesh:
    def test_no_rule_that_admits_the_gateway_reaches_the_path(
        self, render: str
    ) -> None:
        """Breaks if an outside caller can reach a route that asks for no user token."""
        gateway_rules = [
            rule for rule in _memory_rules(render) if GATEWAY in _principals(rule)
        ]
        assert gateway_rules, "the reader of the rules is broken"
        for rule in gateway_rules:
            for operation in _operations(rule):
                assert (
                    EFFECTIVE in operation.get("notPaths", [])
                    and "paths" not in operation
                )

    def test_exactly_one_rule_names_the_path_and_it_admits_the_bff_alone_to_read(
        self, render: str
    ) -> None:
        naming = [
            rule
            for rule in _memory_rules(render)
            if any(
                EFFECTIVE in operation.get("paths", [])
                for operation in _operations(rule)
            )
        ]
        assert len(naming) == 1
        (operation,) = _operations(naming[0])
        assert (_principals(naming[0]), operation["paths"], operation["methods"]) == (
            [_bff_principal(render)],
            [EFFECTIVE],
            ["GET"],
        )

    def test_the_memory_server_is_told_that_reader_and_no_other(
        self, render: str
    ) -> None:
        """Breaks if the route is never mounted in a deployment (the BFF would run on the
        defaults for ever), or admits another identity than the one the mesh admits."""
        env = _memory_env(render)
        assert env["AUDITTRACE_REQUEST_LIMITS_READER"] == "spiffe://" + _bff_principal(
            render
        )
        assert (
            env["AUDITTRACE_REQUEST_LIMITS_READER"]
            == env["AUDITTRACE_REFUSAL_INGEST_WRITER"]
        )

    def test_control_the_refusals_path_is_still_kept_from_the_gateway(
        self, render: str
    ) -> None:
        for rule in _memory_rules(render):
            if GATEWAY in _principals(rule):
                assert all(
                    REFUSALS in operation.get("notPaths", [])
                    for operation in _operations(rule)
                )


@pytest.mark.parametrize("render", sorted(set(RENDERS) - set(CONSOLE)))
def test_without_the_console_nobody_is_named_as_the_reader(render: str) -> None:
    """The route is not mounted where no BFF exists: no identity, no rule for the path."""
    assert "AUDITTRACE_REQUEST_LIMITS_READER" not in _memory_env(render)
    rules = [
        d
        for d in _docs(render)
        if d.get("kind") == "AuthorizationPolicy"
        and d["metadata"]["name"].endswith("-allow-memory")
    ]
    assert all(EFFECTIVE not in json.dumps(rule) for rule in rules)
