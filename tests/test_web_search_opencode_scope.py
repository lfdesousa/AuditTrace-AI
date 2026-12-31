"""B6 WEB-SEARCH-AUDITED (#513): ``audittrace:web_search`` is bound OPTIONAL to the
device-flow client ``audittrace-opencode`` (operator ruling 2026-12-17), and to no other
new client.

Why: the scope was DEFAULT on ``audittrace-librechat`` and on the exchange audience
``audittrace-librechat-search`` only, so a device-flow login that asked for it had the
request silently dropped by Keycloak and the shipped Bruno ``search/01`` could never pass.

Two sites carry the grant on an EXISTING realm (the dev provisioner and the chart
ConfigMap, byte-twins modulo indent) and two realm files carry it on a FRESH realm.

The guard of record is BEHAVIOURAL: ``TestTheProvisionerBindsExactlyTheRuledClients`` runs
the WHOLE provisioner, at each site and from two realm states, against the stateful fake
kcadm of ``tests/test_acl_e2e_failure_diagnostics.py`` and reads which clients end up holding
``audittrace:web_search``. The fake realm holds EVERY client of both realm files (derived by
union of ``clientId``, never listed by hand), except the five the provisioner creates itself
(``PROVISIONER_CREATES``, pinned against a plain run). A bind to a seeded real client is
applied, not skipped as ``not found``, whatever the syntax. For a client the script creates
the run proves only the FINAL state: a bind placed before that client's ensure step is
skipped as ``not found`` (the client is absent), and the later strip step of the script
removes unpinned scopes anyway. Two rounds of regexes over bash
each missed a real bind path, so the static tests that stay are the facts the run cannot
see: the array literals, the twin blocks, and that the literal ``audittrace:web_search``
appears at both sites only in the three ruled arrays, comments and the audience client JSON.
"""

from __future__ import annotations

import functools
import json
import re
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.test_acl_e2e_failure_diagnostics import (
    RunFullHarness,
    _listening_socket,
    _run_full_state,
)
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

# The only bash arrays that may hold the scope (SRCH_SCOPES, the opencode array and
# SRCH_AUD_DEFAULT_SCOPES, measured on the tree at both sites).
RULED_ARRAYS = ("SRCH_SCOPES", ARRAY, "SRCH_AUD_DEFAULT_SCOPES")


def _arrays(site: Path) -> tuple[dict[str, str], set[int]]:
    """Every bash array literal as ``{name: body}`` plus the line indexes inside arrays.

    A multi-line array runs to the first line that is just ``)``; a one-line array to its
    closing ``)``. A ``name+=(...)`` append is NOT an array here, so its literal is a stray
    line for the literal test.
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
    def test_no_search_bind_loop_names_a_forbidden_client(self, site: Path) -> None:
        """Cheap text fact; the run below is the proof."""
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


# The set of (client, kind) that must hold the scope after a full run, MEASURED on the
# r1 commit with the fake kcadm (all-absent and already-provisioned realm, both sites):
# the two LibreChat clients default, the device-flow client optional. Nothing else.
EXPECTED_HOLDERS = [
    ("audittrace-librechat", "default"),
    ("audittrace-librechat-search", "default"),
    (OPENCODE, "optional"),
]

# The clients the provisioner creates itself, MEASURED from a plain run at both sites (fresh
# realm: all five; provisioned realm: the two it still creates). The test below pins the
# helper's result to this set, so a widened exclusion cannot silently un-seed a real client.
PROVISIONER_CREATES = frozenset(
    {
        "audittrace-acl-e2e",
        "audittrace-librechat-chat",
        "audittrace-librechat-evidence",
        "audittrace-librechat-search",
        "audittrace-session-e2e",
    }
)

# audittrace-restricted (SC-09) is seeded with a known set; the run must leave it as is.
RESTRICTED_SEED_DEFAULT = ["audittrace:query", "memory:conversational:read-own"]


def _with_restricted(state: dict[str, Any]) -> dict[str, Any]:
    state["clients"].append(
        {
            "id": "preexisting-restricted",
            "clientId": RESTRICTED,
            "body": {"clientId": RESTRICTED},
            "default": [
                {"id": f"seed-{n}", "name": n} for n in RESTRICTED_SEED_DEFAULT
            ],
            "optional": [],
            "mappers": [],
        }
    )
    return state


def _realm_client_ids() -> set[str]:
    """Every clientId of the dev realm file and of the chart's rendered realm, unioned."""
    return {c["clientId"] for _label, r in _realms() for c in r["clients"]}


def _with_every_realm_client(
    state: dict[str, Any], created_by_script: frozenset[str]
) -> dict[str, Any]:
    """Add a bare entry for every realm client the provisioner does NOT create itself.

    The ones it creates must stay absent (a pre-seeded bare one would take its verify path
    and fail on drift, which is a different run); a bind to one of those BEFORE its ensure
    step is skipped as ``not found``, so for them the run proves the final state only.
    Everything else is seeded, so a bind to ANY real client is applied, not skipped with
    ``not found``.
    """
    present = {c["clientId"] for c in state["clients"]}
    for i, cid in enumerate(sorted(_realm_client_ids() - present - created_by_script)):
        state["clients"].append(
            {
                "id": f"realm-{i}",
                "clientId": cid,
                "body": {"clientId": cid},
                "default": [],
                "optional": [],
                "mappers": [],
            }
        )
    return state


def _execute(tmp_path: Path, site: Path, state: dict[str, Any]) -> dict[str, Any]:
    srv, port = _listening_socket()
    with closing(srv):
        h = RunFullHarness(tmp_path, site)
        proc = h.run(state=state, tcp_port=port)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "memory-scopes provisioning complete" in proc.stdout
    final: dict[str, Any] = json.loads(h.state_path.read_text(encoding="utf-8"))
    return final


@functools.cache
def _created_by_script(site: Path, e2e_present: bool) -> frozenset[str]:
    """The clients the provisioner creates: final clients of a plain run minus the seed."""
    with tempfile.TemporaryDirectory() as td:
        seed = _with_restricted(
            _run_full_state(scopes_present=False, e2e_present=e2e_present)
        )
        before = {c["clientId"] for c in seed["clients"]}
        final = _execute(Path(td), site, seed)
    return frozenset(c["clientId"] for c in final["clients"]) - before


def _run_provisioner(
    tmp_path: Path, site: Path, *, e2e_present: bool
) -> dict[str, Any]:
    """Run the WHOLE provisioner at ``site`` under the fake kcadm, return the final state."""
    state = _with_every_realm_client(
        _with_restricted(
            _run_full_state(scopes_present=False, e2e_present=e2e_present)
        ),
        _created_by_script(site, e2e_present),
    )
    return _execute(tmp_path, site, state)


def _holders(state: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted(
        (c["clientId"], kind)
        for c in state["clients"]
        for kind in ("default", "optional")
        if any(s["name"] == WEB_SEARCH for s in c[kind])
    )


class TestTheFakeRealmHoldsEveryRealClient:
    """The fake realm cannot go vacuous: its client set is the union of both realm files."""

    NAMED = (
        "opencode-agent",
        "continue-agent",
        "roocode-agent",
        "inject-memory",
        "audittrace-dev",
    )

    def test_the_derived_set_is_not_empty_and_includes_the_machine_clients(
        self,
    ) -> None:
        ids = _realm_client_ids()
        assert len(ids) >= 16
        assert set(self.NAMED) <= ids

    def test_both_realm_files_contribute(self) -> None:
        per_file = [{c["clientId"] for c in r["clients"]} for _l, r in _realms()]
        assert len(per_file) == 2 and all(per_file)
        assert _realm_client_ids() == per_file[0] | per_file[1]

    @SITES
    @pytest.mark.parametrize("e2e_present", [False, True], ids=["fresh", "provisioned"])
    def test_the_created_set_is_the_pinned_one_and_the_seed_covers_the_rest(
        self, site: Path, e2e_present: bool
    ) -> None:
        created = _created_by_script(site, e2e_present)
        assert "audittrace-librechat-search" in created
        assert created <= PROVISIONER_CREATES
        if not e2e_present:
            assert created == PROVISIONER_CREATES
        state = _with_every_realm_client(
            _with_restricted(
                _run_full_state(scopes_present=False, e2e_present=e2e_present)
            ),
            created,
        )
        seeded = [c["clientId"] for c in state["clients"]]
        assert set(self.NAMED) <= set(seeded)
        assert len(seeded) == len(set(seeded)), "a client was seeded twice"
        assert not created & set(seeded)
        assert _realm_client_ids() <= set(seeded) | created

    @SITES
    @pytest.mark.parametrize("e2e_present", [False, True], ids=["fresh", "provisioned"])
    def test_the_provisioner_creates_the_search_audience_client_itself(
        self, site: Path, e2e_present: bool
    ) -> None:
        assert "audittrace-librechat-search" in _created_by_script(site, e2e_present)


@pytest.mark.parametrize("e2e_present", [False, True], ids=["fresh", "provisioned"])
class TestTheProvisionerBindsExactlyTheRuledClients:
    """Execute each site end to end and read what it actually bound. Neuters (r2 B1, B2,
    B4-B8, N1-N5, N10, N10b, N12-N15): every one changes who holds the scope, so every
    one reddens ``test_the_holders_of_the_scope_are_exactly_the_ruled_three``."""

    @SITES
    def test_the_holders_of_the_scope_are_exactly_the_ruled_three(
        self, tmp_path: Path, site: Path, e2e_present: bool
    ) -> None:
        state = _run_provisioner(tmp_path, site, e2e_present=e2e_present)
        assert any(s["name"] == WEB_SEARCH for s in state["scopes"]), (
            "scope not ensured"
        )
        assert _holders(state) == EXPECTED_HOLDERS

    @SITES
    def test_opencode_holds_what_webui_holds_plus_only_its_ruled_scopes(
        self, tmp_path: Path, site: Path, e2e_present: bool
    ) -> None:
        """Both are device-flow style clients on the SAME ``CLIENT_KIND`` fan-out, so the
        only legitimate differences are the ruled ones: the search scope and, since 2026-12-29,
        the two role-gated corpus image scopes. Any other scope bound to (or dropped from)
        opencode alone breaks the equality."""
        state = _run_provisioner(tmp_path, site, e2e_present=e2e_present)
        by_id = {c["clientId"]: c for c in state["clients"]}
        names = {
            cid: {
                k: {s["name"] for s in by_id[cid][k]} for k in ("default", "optional")
            }
            for cid in (OPENCODE, "audittrace-webui")
        }
        assert names[OPENCODE]["default"] == names["audittrace-webui"]["default"]
        assert names[OPENCODE]["optional"] == names["audittrace-webui"]["optional"] | {
            WEB_SEARCH,
            "memory:corpus:images:read",
            "memory:corpus:images:write",
        }

    @SITES
    def test_the_search_audience_client_holds_the_search_scope_and_nothing_else(
        self, tmp_path: Path, site: Path, e2e_present: bool
    ) -> None:
        state = _run_provisioner(tmp_path, site, e2e_present=e2e_present)
        (aud,) = [
            c
            for c in state["clients"]
            if c["clientId"] == "audittrace-librechat-search"
        ]
        assert [s["name"] for s in aud["default"]] == [WEB_SEARCH]
        assert aud["optional"] == []

    @SITES
    def test_restricted_is_left_exactly_as_it_was(
        self, tmp_path: Path, site: Path, e2e_present: bool
    ) -> None:
        """SC-09: no scope at all is added to (or removed from) audittrace-restricted."""
        state = _run_provisioner(tmp_path, site, e2e_present=e2e_present)
        (restricted,) = [c for c in state["clients"] if c["clientId"] == RESTRICTED]
        assert sorted(s["name"] for s in restricted["default"]) == sorted(
            RESTRICTED_SEED_DEFAULT
        )
        assert restricted["optional"] == []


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
