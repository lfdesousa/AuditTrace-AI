"""B6 WEB-SEARCH-AUDITED (#513): ``audittrace:web_search`` is bound OPTIONAL to the
device-flow client ``audittrace-opencode`` (operator ruling 2026-12-17), and to no other
new client.

Why: the scope was DEFAULT on ``audittrace-librechat`` and on the exchange audience
``audittrace-librechat-search`` only, so a device-flow login that asked for it had the
request silently dropped by Keycloak and the shipped Bruno ``search/01`` could never pass.

Two sites carry the grant on an EXISTING realm (the dev provisioner and the chart
ConfigMap, byte-twins modulo indent) and two realm files carry it on a FRESH realm.

Neuters (each alone, restored; recorded in the build record):

* delete the opencode bind loop in either site -> the loop tests RED;
* bind it ``default`` instead of ``optional`` -> the kind test RED;
* add a ``bind_scope "audittrace-restricted" ...`` to the loop, or fold the scope into
  ``SCOPES`` / ``CLIENT_KIND`` -> the no-widening tests RED;
* drop the scope from ``audittrace-opencode`` ``optionalClientScopes`` in either realm
  file -> the realm tests RED; add it to ``audittrace-restricted`` -> the SC-09 test RED.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.test_chart_drift_guards import (
    REPO_ROOT,
    _render,
    _rendered_realm_json,
)
from tests.test_chart_drift_guards_acl_write import CONFIGMAP, SCRIPT

WEB_SEARCH = "audittrace:web_search"
OPENCODE = "audittrace-opencode"
RESTRICTED = "audittrace-restricted"
ARRAY = "SRCH_OPENCODE_OPTIONAL_SCOPES"

SITES = pytest.mark.parametrize(
    "site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"]
)

_LOOP = re.compile(
    r'^[ ]*for SCOPE in "\$\{(?P<arr>[A-Z_]+)\[@\]\}"; do\n(?P<body>.*?)^\s*done\n',
    re.M | re.S,
)


def _search_loops(site: Path) -> list[tuple[str, str]]:
    """Every ``for SCOPE in "${SRCH_*[@]}"`` loop as ``(array, body)``."""
    text = site.read_text(encoding="utf-8")
    return [
        (m.group("arr"), m.group("body"))
        for m in _LOOP.finditer(text)
        if m.group("arr").startswith("SRCH_")
    ]


def _opencode_block(site: Path) -> str:
    """The array and the bind section of the opencode grant, de-indented to the script's."""
    text = site.read_text(encoding="utf-8")
    arr = text.rindex("\n", 0, text.index(f"{ARRAY}=(")) + 1
    arr_end = text.index(")\n", arr) + 2
    sec = (
        text.rindex(
            "\n", 0, text.index("# ----- Bind the web search scope to the device-flow")
        )
        + 1
    )
    sec_end = text.index("done\n", text.index(f'for SCOPE in "${{{ARRAY}[@]}}"')) + 5
    indent = 4 if site == CONFIGMAP else 0
    return "\n".join(
        line[indent:]
        for chunk in (text[arr:arr_end], text[sec:sec_end])
        for line in chunk.splitlines()
    )


def _realms() -> list[tuple[str, dict[str, Any]]]:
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


class TestTheHookBindsTheSearchScopeOptionalToOpencode:
    @SITES
    def test_the_array_is_the_search_scope_and_nothing_else(self, site: Path) -> None:
        text = site.read_text(encoding="utf-8")
        m = re.search(rf"^\s*{ARRAY}=\((.*?)\)$", text, re.M | re.S)
        assert m is not None, f"{site.name}: {ARRAY} array missing"
        assert re.findall(r'"([^"]+)"', m.group(1)) == [WEB_SEARCH]

    @SITES
    def test_exactly_one_loop_binds_it_to_opencode_as_optional(
        self, site: Path
    ) -> None:
        loops = [b for arr, b in _search_loops(site) if arr == ARRAY]
        assert len(loops) == 1, f"{site.name}: expected ONE {ARRAY} bind loop"
        assert re.findall(r'bind_scope "([^"]+)" "([^"]+)" "([^"]+)"', loops[0]) == [
            (OPENCODE, "${SCOPE}", "optional")
        ]

    @SITES
    def test_the_set_of_clients_bound_to_a_search_scope_is_exactly_three(
        self, site: Path
    ) -> None:
        bound: list[tuple[str, str]] = []
        for _arr, body in _search_loops(site):
            bound += [
                (c, k)
                for c, _s, k in re.findall(
                    r'bind_scope "([^"]+)" "([^"]+)" "([^"]+)"', body
                )
            ]
        assert sorted(bound) == [
            ("${SRCH_AUD_CLIENT_ID}", "default"),
            ("audittrace-librechat", "default"),
            (OPENCODE, "optional"),
        ]

    @SITES
    def test_restricted_webui_curator_and_admin_are_never_bound(
        self, site: Path
    ) -> None:
        for _arr, body in _search_loops(site):
            for forbidden in (
                RESTRICTED,
                "audittrace-webui",
                "audittrace-curator",
                "admin-client",
            ):
                assert forbidden not in body, (
                    f"{site.name}: {forbidden} in a search loop"
                )

    @SITES
    def test_the_scope_is_not_folded_into_the_shared_scopes_array(
        self, site: Path
    ) -> None:
        """``SCOPES`` fans out through ``CLIENT_KIND`` (admin-client default, opencode and
        webui optional): putting the scope there would widen it to webui and admin-client."""
        text = site.read_text(encoding="utf-8")
        m = re.search(r"^\s*SCOPES=\(([^)]*)\)", text, re.M)
        assert m is not None
        assert WEB_SEARCH not in m.group(1)

    def test_the_two_sites_carry_the_same_block(self) -> None:
        assert _opencode_block(SCRIPT) == _opencode_block(CONFIGMAP)


class TestTheRealmsCarryTheSameGrantOnAFreshRealm:
    def test_opencode_holds_it_optional_never_default(self) -> None:
        for label, realm in _realms():
            c = _client(realm, OPENCODE)
            assert WEB_SEARCH in c["optionalClientScopes"], label
            assert WEB_SEARCH not in c["defaultClientScopes"], label

    def test_restricted_holds_it_in_neither_scope_set(self) -> None:
        """SC-09: the exact sets, not a substring; Keycloak drops what is not offered."""
        for label, realm in _realms():
            c = _client(realm, RESTRICTED)
            assert WEB_SEARCH not in c["defaultClientScopes"], label
            assert WEB_SEARCH not in c["optionalClientScopes"], label

    def test_the_holders_are_exactly_the_three_ruled_clients(self) -> None:
        for label, realm in _realms():
            holders = sorted(
                (c["clientId"], WEB_SEARCH in c.get("defaultClientScopes", []))
                for c in realm["clients"]
                if WEB_SEARCH
                in c.get("defaultClientScopes", []) + c.get("optionalClientScopes", [])
            )
            assert holders == [
                ("audittrace-librechat", True),
                ("audittrace-librechat-search", True),
                (OPENCODE, False),
            ], label


class TestTheBrunoSearchDocsTellTheTruthAboutScopes:
    """The docs once claimed the default login holds ``audittrace:admin`` (wrong twice:
    the scope is optional AND gated by the realm role ``audittrace-admin``) and that
    ``audittrace:web_search`` could be had by asking for it (it could not).

    Neuters: restore the old sentence in any of 03/04/06/07 -> the admin tests RED; drop
    the opencode wording from 01 -> the 01 test RED.
    """

    _DIR = REPO_ROOT / "bruno" / "audittrace" / "search"
    _ADMIN_FILES = (
        "03-read-policy-put.bru",
        "04-read-policy-invalid.bru",
        "06-read-policy-engines.bru",
        "07-read-policy-engine-outside.bru",
    )

    @staticmethod
    def _docs(name: str) -> str:
        text = (TestTheBrunoSearchDocsTellTheTruthAboutScopes._DIR / name).read_text(
            encoding="utf-8"
        )
        m = re.search(r"^docs \{\n(.*?)^\}", text, re.M | re.S)
        assert m is not None, f"{name}: no docs block"
        return " ".join(m.group(1).split())

    @pytest.mark.parametrize("name", _ADMIN_FILES)
    def test_admin_requests_name_both_the_scope_request_and_the_realm_role(
        self, name: str
    ) -> None:
        docs = self._docs(name)
        assert 'AUDITTRACE_EXTRA_SCOPES="audittrace:admin"' in docs
        assert "realm role `audittrace-admin`" in docs

    @pytest.mark.parametrize("name", _ADMIN_FILES)
    def test_no_doc_says_the_default_login_holds_admin(self, name: str) -> None:
        docs = self._docs(name)
        assert "held by the default login" not in docs
        assert not re.search(r"audittrace:admin`\s*\(the default login\)", docs)

    def test_01_requests_the_scope_and_says_it_is_bound_to_opencode(self) -> None:
        docs = self._docs("01-search.bru")
        assert 'AUDITTRACE_EXTRA_SCOPES="audittrace:web_search"' in docs
        assert "OPTIONAL to the device-flow client `audittrace-opencode`" in docs
        assert "already hold `audittrace:admin`" not in docs

    def test_05_names_the_audit_scope_as_a_default(self) -> None:
        assert "`audittrace:audit`, in the default login scopes" in self._docs(
            "05-interaction-readback.bru"
        )
