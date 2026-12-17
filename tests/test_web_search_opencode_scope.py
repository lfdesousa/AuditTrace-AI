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
  file -> the realm tests RED; add it to ``audittrace-restricted`` -> the SC-09 test RED;
* add the scope to ANY other bash array (``CORPUS_SCOPES`` is bound OPTIONAL to
  ``admin-client``), append it with ``+=``, pass it as a literal to ``bind_scope``, or
  iterate a search array in another bind loop -> the every-bind-path tests RED.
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


_ARRAY_START = re.compile(r"^\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)=\((?P<rest>.*)$")
_ANY_LOOP = re.compile(
    r"^[ ]*for \w+ in (?P<words>[^\n]*); do\n(?P<body>.*?)^\s*done\n", re.M | re.S
)
_BIND = re.compile(r'bind_scope "([^"]+)" "([^"]+)" "([^"]+)"')

# The only bash arrays that may hold the scope, each with the one (client, kind) its
# own loop may bind it to. Measured on the tree: SRCH_SCOPES, SRCH_OPENCODE_OPTIONAL_SCOPES
# and SRCH_AUD_DEFAULT_SCOPES are the only arrays containing the literal, in both sites.
RULED_ARRAYS: dict[str, tuple[str, str]] = {
    "SRCH_SCOPES": ("audittrace-librechat", "default"),
    ARRAY: (OPENCODE, "optional"),
    "SRCH_AUD_DEFAULT_SCOPES": ("${SRCH_AUD_CLIENT_ID}", "default"),
}


def _arrays(site: Path) -> tuple[dict[str, str], set[int]]:
    """Every bash array literal as ``{name: body}`` plus the line indexes inside arrays.

    A multi-line array runs to the first line that is just ``)``; a one-line array to its
    closing ``)``. A ``name+=(...)`` append is NOT an array here, so its literal is a stray
    line for the next test.
    """
    lines = site.read_text(encoding="utf-8").splitlines()
    found: dict[str, str] = {}
    inside: set[int] = set()
    i = 0
    while i < len(lines):
        m = _ARRAY_START.match(lines[i])
        if m is None:
            i += 1
            continue
        rest, span = m.group("rest"), [i]
        if not rest.rstrip().endswith(")"):
            i += 1
            while i < len(lines) and lines[i].strip() != ")":
                rest += "\n" + lines[i]
                span.append(i)
                i += 1
            span.append(i)
        found[m.group("name")] = found.get(m.group("name"), "") + rest
        inside.update(span)
        i += 1
    return found, inside


def _loops(site: Path) -> list[tuple[str, str]]:
    """Every ``for X in <words>; do ... done`` as ``(words, body)``."""
    text = site.read_text(encoding="utf-8")
    return [(m.group("words"), m.group("body")) for m in _ANY_LOOP.finditer(text)]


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
    def test_every_array_holding_the_scope_is_one_of_the_three_ruled(
        self, site: Path
    ) -> None:
        """Adding the scope to ANY other array (``CORPUS_SCOPES`` is bound OPTIONAL to
        ``admin-client``) widens it without touching a search loop."""
        arrays, _inside = _arrays(site)
        holders = sorted(n for n, body in arrays.items() if WEB_SEARCH in body)
        assert holders == sorted(RULED_ARRAYS), f"{site.name}: {holders}"

    @SITES
    def test_the_literal_appears_nowhere_else_outside_comments(
        self, site: Path
    ) -> None:
        """No ``+=`` append, no literal handed straight to ``bind_scope``: outside the
        arrays only comments and the audience client JSON may name the scope."""
        _arrays_found, inside = _arrays(site)
        stray = [
            (n + 1, line.strip()[:80])
            for n, line in enumerate(site.read_text(encoding="utf-8").splitlines())
            if WEB_SEARCH in line
            and n not in inside
            and not line.lstrip().startswith("#")
            and not line.lstrip().startswith("SRCH_AUD_CLIENT_JSON=")
        ]
        assert stray == [], f"{site.name}: {stray}"

    @SITES
    def test_each_ruled_array_is_bound_only_by_its_own_loop_to_its_own_client(
        self, site: Path
    ) -> None:
        """A loop that binds and iterates a ruled array must iterate ONLY it and bind
        exactly its ruled (client, kind); the multi-array ensure loop binds nothing."""
        binding: dict[str, list[list[tuple[str, str]]]] = {n: [] for n in RULED_ARRAYS}
        for words, body in _loops(site):
            names = re.findall(r"\$\{([A-Za-z_]+)\[@\]\}", words)
            hit = [n for n in names if n in RULED_ARRAYS]
            binds = [(c, k) for c, _s, k in _BIND.findall(body)]
            if not hit or not binds:
                continue
            assert names == hit and len(hit) == 1, (
                f"{site.name}: a bind loop mixes a search array with {names}"
            )
            binding[hit[0]].append(binds)
        for name, expected in RULED_ARRAYS.items():
            assert binding[name] == [[expected]], f"{site.name}: {name} {binding[name]}"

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
