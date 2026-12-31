"""The device-flow client ``audittrace-opencode`` offers the three corpus READ scopes as
OPTIONAL (operator decision 2026-12-31), so a login that asks for them can read the shared
corpus. Nothing wider: no corpus write, no ``ai_research_papers``, never a default, and
nothing for ``audittrace-restricted`` (SC-09). The ``corpus-curator`` realm role still gates
the three scopes, so offering them on the client grants them to role holders only.

Both realm files are read: the dev file and the chart file as ``helm template`` renders it.

Falsifiable (each neuter was run against this file, see the build record):

* drop one of the three from a realm file's ``optionalClientScopes`` -> the optional test and
  the holders test fail;
* move one to ``defaultClientScopes`` -> the default test and the holders test fail;
* add a corpus ``:write`` or ``ai_research_papers`` scope to the client -> the forbidden test
  fails;
* add a corpus scope to ``audittrace-restricted`` -> the restricted test fails;
* offer one of the three on any other client -> the holders test fails;
* drop the ``corpus-curator`` mapping of one of the three -> the role-gate test fails.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.test_chart_drift_guards import (
    REPO_ROOT,
    _render,
    _rendered_realm_json,
)

OPENCODE = "audittrace-opencode"
RESTRICTED = "audittrace-restricted"
CURATOR_ROLE = "corpus-curator"
READ_SCOPES = (
    "memory:corpus:decisions:read",
    "memory:corpus:skills:read",
    "memory:corpus:semantic:read",
)
CORPUS_PREFIX = "memory:corpus:"


@pytest.fixture(scope="module")
def realms() -> list[tuple[str, dict[str, Any]]]:
    dev = json.loads(
        (REPO_ROOT / "keycloak" / "realm-audittrace.json").read_text(encoding="utf-8")
    )
    return [
        ("keycloak/realm-audittrace.json", dev),
        (
            "charts/audittrace/files/realm-audittrace.json (rendered)",
            _rendered_realm_json(_render()),
        ),
    ]


def _client(realm: dict[str, Any], client_id: str) -> dict[str, Any]:
    for c in realm["clients"]:
        if c["clientId"] == client_id:
            found: dict[str, Any] = c
            return found
    raise AssertionError(f"{client_id} missing from the realm")


def _corpus(client: dict[str, Any], kind: str) -> list[str]:
    return sorted(s for s in client.get(kind, []) if s.startswith(CORPUS_PREFIX))


class TestOpencodeOffersTheCorpusReadScopes:
    def test_the_three_read_scopes_are_optional(
        self, realms: list[tuple[str, dict[str, Any]]]
    ) -> None:
        for label, realm in realms:
            optional = _client(realm, OPENCODE)["optionalClientScopes"]
            missing = [s for s in READ_SCOPES if s not in optional]
            assert not missing, f"{label}: {OPENCODE} does not offer {missing}"

    def test_no_corpus_scope_is_a_default(
        self, realms: list[tuple[str, dict[str, Any]]]
    ) -> None:
        for label, realm in realms:
            client = _client(realm, OPENCODE)
            assert _corpus(client, "defaultClientScopes") == [], label

    def test_no_corpus_write_and_no_ai_research_papers_scope(
        self, realms: list[tuple[str, dict[str, Any]]]
    ) -> None:
        for label, realm in realms:
            client = _client(realm, OPENCODE)
            held = _corpus(client, "defaultClientScopes") + _corpus(
                client, "optionalClientScopes"
            )
            forbidden = [
                s for s in held if s.endswith(":write") or "ai_research_papers" in s
            ]
            assert forbidden == [], f"{label}: {forbidden}"

    def test_restricted_holds_no_corpus_scope(
        self, realms: list[tuple[str, dict[str, Any]]]
    ) -> None:
        """SC-09: neither scope set; Keycloak silently drops what a client does not offer."""
        for label, realm in realms:
            client = _client(realm, RESTRICTED)
            assert _corpus(client, "defaultClientScopes") == [], label
            assert _corpus(client, "optionalClientScopes") == [], label

    def test_the_holders_of_each_read_scope_are_exactly_these(
        self, realms: list[tuple[str, dict[str, Any]]]
    ) -> None:
        """No other client gained one. The hosted curator client exists only in the dev
        realm file here (the chart declares it only with ``webui.enabled``)."""
        expected_common = [
            ("admin-client", False),
            (OPENCODE, False),
        ]
        for label, realm in realms:
            for scope in READ_SCOPES:
                holders = sorted(
                    (c["clientId"], scope in c.get("defaultClientScopes", []))
                    for c in realm["clients"]
                    if scope
                    in c.get("defaultClientScopes", [])
                    + c.get("optionalClientScopes", [])
                )
                curator = (
                    [("audittrace-curator", True)]
                    if any(
                        c["clientId"] == "audittrace-curator" for c in realm["clients"]
                    )
                    else []
                )
                assert holders == sorted(expected_common + curator), (label, scope)

    def test_the_curator_role_still_gates_each_read_scope(
        self, realms: list[tuple[str, dict[str, Any]]]
    ) -> None:
        """Offering the scope on a client grants it to nobody without the realm role."""
        for label, realm in realms:
            mapped = {
                m.get("clientScope"): m.get("roles") for m in realm["scopeMappings"]
            }
            for scope in READ_SCOPES:
                assert mapped.get(scope) == [CURATOR_ROLE], (label, scope)
