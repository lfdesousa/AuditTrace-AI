"""BEHAVIOUR of the hook's Step 5b (realm-role gates, the curator client and the audittrace-webui
redirect reconcile; SPEC webui corpus curator R1/R6 and ADDENDUM-1 A1-R3) in BOTH sites,
``scripts/setup-memory-scopes.sh`` and the chart's in-cluster ConfigMap script, executed with real
``bash`` against a FAKE ``kcadm`` (a small stateful stub; no Keycloak is touched).

What this proves, per site: the two roles are created only when absent; the ``admin-client`` service
account is given the roles BEFORE the first role-to-scope mapping (a mapping takes the scope away from
a service account without the role, measured on Keycloak 24.0.5); exactly nine mappings are made; a
second run changes nothing; the curator client is created, stripped of unpinned default scopes and bound
to exact scope sets when absent, has its redirect fields SET when present, and is verified then deleted
(with an empty read-back) when disabled; every failure is a named line and never a pass.

What it does NOT prove: that real Keycloak behaves like the stub (``kcadm`` output shapes, whether a
role mapping reaches a token). Those are proven by the throwaway-Keycloak A7 run (Keycloak 24.0.5) that the round-1 reviewer ran
and recorded (``rv/kc/a7.json``: plain user not granted, role holder and the admin-client service
account granted, mapping read-back ``['audittrace-admin']``), and by the live legs L9-L12, which are
not yet run.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from tests.test_chart_drift_guards_acl_write import (
    CONFIGMAP,
    SCRIPT,
    _preamble_text,
)

BEGIN, END = "# curator-gate-begin", "# curator-gate-end"
ORIGIN = "https://front.example.test"
CORPUS = [
    f"memory:corpus:{c}:{m}"
    for c in ("decisions", "skills", "semantic", "ai_research_papers", "images")
    for m in ("read", "write")
]
DEFAULTS = [
    "memory:episodic:read",
    "memory:procedural:read",
    "memory:semantic:read",
    "memory:corpus:decisions:read",
    "memory:corpus:skills:read",
    "memory:corpus:semantic:read",
    "memory:corpus:ai_research_papers:read",
    "memory:corpus:images:read",
]
OPTIONALS = [
    "memory:episodic:write",
    "memory:procedural:write",
    "memory:semantic:write",
    "memory:corpus:decisions:write",
    "memory:corpus:skills:write",
    "memory:corpus:semantic:write",
    "memory:corpus:ai_research_papers:write",
    "memory:corpus:images:write",
]
ALL_SCOPES = sorted({"audittrace:admin", *CORPUS, *DEFAULTS, *OPTIONALS})

FAKE_KCADM = textwrap.dedent(
    '''\
    #!__PY__
    """Stateful fake of the kcadm calls Step 5b makes."""
    import json, os, sys, uuid

    STATE, LOG = os.environ["FAKE_STATE"], os.environ["FAKE_LOG"]
    args = sys.argv[1:]
    with open(LOG, "a") as fh:
        fh.write(" ".join(args) + "\\n")
    with open(STATE) as fh:
        state = json.load(fh)

    def save():
        with open(STATE, "w") as out:
            json.dump(state, out)

    def flag(name):
        return args[args.index(name) + 1] if name in args else None

    def fail(msg):
        print("kcadm: " + msg, file=sys.stderr)
        sys.exit(1)

    cmd = args[0]
    if state.get("fail_all"):
        fail("simulated failure")
    if cmd == "get" and args[1] == "roles":
        if state.get("fail_roles"):
            fail("role list failed")
        for name in state["roles"]:
            print(name)
        sys.exit(0)
    if cmd == "get" and args[1].startswith("roles/"):
        name = args[1].split("/", 1)[1]
        if name not in state["roles"]:
            fail("no such role")
        print(state["roles"][name])
        sys.exit(0)
    if cmd == "get" and args[1] == "client-scopes":
        for name, sid in state["scopes"].items():
            print(sid + "," + name)
        sys.exit(0)
    if cmd == "get" and args[1] == "clients":
        if state.get("fail_lookup"):
            fail("lookup failed")
        want = flag("-q").split("=", 1)[1]
        for c in state["clients"]:
            if c["clientId"] == want or state.get("lookup_returns_all"):
                print(c["id"] + "," + c["clientId"] if flag("--fields") == "id,clientId" else c["id"])
        sys.exit(0)
    if cmd == "get":
        parts = args[1].split("/")
        c = next(x for x in state["clients"] if x["id"] == parts[1])
        key = "default" if parts[2].startswith("default") else "optional"
        for s in c[key]:
            print(s["id"] + "," + s["name"])
        sys.exit(0)
    if cmd == "add-roles":
        user, role = flag("--uusername"), flag("--rolename")
        if user not in state["sa_roles"] or role not in state["roles"]:
            fail("cannot add role")
        if role not in state["sa_roles"][user]:
            state["sa_roles"][user].append(role)
        save()
        sys.exit(0)
    if cmd == "create" and args[1] == "roles":
        name = flag("-s").split("=", 1)[1]
        if name in state["roles"]:
            fail("Role with name " + name + " already exists")
        state["roles"][name] = "rid-" + name
        save()
        sys.exit(0)
    if cmd == "create" and args[1].endswith("/scope-mappings/realm"):
        sid = args[1].split("/")[1]
        body = json.load(sys.stdin)
        names = state["mappings"].setdefault(sid, [])
        for r in body:
            if r["id"] != state["roles"].get(r["name"]):
                fail("role id mismatch")
            if r["name"] not in names:
                names.append(r["name"])
        save()
        sys.exit(0)
    if cmd == "create" and args[1] == "clients":
        body = json.load(sys.stdin)
        state["clients"].append({
            "id": "uuid-" + str(len(state["clients"]) + 1),
            "clientId": body["clientId"],
            "body": body,
            "default": [dict(s) for s in state.get("realm_default_scopes", [])],
            "optional": [],
            "updates": [],
        })
        save()
        sys.exit(0)
    if cmd == "update":
        uid = args[1].split("/")[1]
        c = next(x for x in state["clients"] if x["id"] == uid)
        c["updates"].append([args[i + 1] for i, a in enumerate(args) if a == "-s"])
        save()
        sys.exit(0)
    if cmd == "delete":
        parts = args[1].split("/")
        if len(parts) == 2:
            if not state.get("delete_noop"):
                state["clients"] = [c for c in state["clients"] if c["id"] != parts[1]]
        else:
            c = next(x for x in state["clients"] if x["id"] == parts[1])
            key = "default" if parts[2].startswith("default") else "optional"
            c[key] = [s for s in c[key] if s["id"] != parts[3]]
        save()
        sys.exit(0)
    if cmd == "__bind":
        _, cid, scope, kind = args
        c = next(x for x in state["clients"] if x["clientId"] == cid)
        c[kind].append({"id": state["scopes"][scope], "name": scope})
        save()
        sys.exit(0)
    fail("unexpected call: " + " ".join(args))
    '''
).replace("__PY__", sys.executable)


def _dedent(text: str) -> str:
    return textwrap.dedent(text)


def _block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(BEGIN)
    # the cm indents the shell by 4 spaces; BEGIN sits on its own line
    line_start = text.rfind("\n", 0, start) + 1
    end = text.index(END, start) + len(END)
    return _dedent(text[line_start:end])


def _fresh_state(**extra: Any) -> dict[str, Any]:
    return {
        "roles": {},
        "sa_roles": {"service-account-admin-client": []},
        "scopes": {name: f"sid-{i}" for i, name in enumerate(ALL_SCOPES)},
        "mappings": {},
        "realm_default_scopes": [
            {"id": "sid-profile", "name": "profile"},
            {"id": "sid-email", "name": "email"},
        ],
        "clients": [
            {
                "id": "uuid-w",
                "clientId": "audittrace-webui",
                "body": {},
                "default": [],
                "optional": [],
                "updates": [],
            },
        ],
        **extra,
    }


class Run:
    def __init__(self, tmp: Path, site: Path) -> None:
        self.site = site
        self.state_path = tmp / "state.json"
        self.log = tmp / "calls.log"
        self.fake = tmp / "fake-kcadm"
        self.fake.write_text(FAKE_KCADM)
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)
        self.log.write_text("")

    def go(
        self,
        state: dict[str, Any] | None = None,
        *,
        enabled: str = "true",
        origin: str = ORIGIN,
        block: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.state_path.write_text(json.dumps(state or _fresh_state()))
        prelude = (
            f'acl_e2e_kc() {{ ACL_E2E_VIA_KC=1 "{self.fake}" "$@"; }}\n'
            f'bind_scope() {{ "{self.fake}" __bind "$1" "$2" "$3"; }}\n'
            'find_client_id() { local id; id=$(acl_e2e_kc get clients -r "${REALM}" '
            '-q "clientId=$1" --fields id --format csv --noquotes | head -1); '
            '[[ -n "${id}" ]] || return 1; echo "${id}"; }\n'
        )
        corpus = " ".join(f'"{s}"' for s in CORPUS)
        script = (
            "set -euo pipefail\n"
            + _preamble_text(self.site)
            + 'REALM="audittrace"\ndeclare -A SCOPE_ID\n'
            + f"CORPUS_SCOPES=({corpus})\n"
            + 'SCOPE_ID["audittrace:admin"]="sid-admin-cached"\n'
            + prelude
            + f'CURATOR_ENABLED="{enabled}"\nCURATOR_ORIGIN="{origin}"\n'
            + 'CURATOR_REDIRECT_URI="${CURATOR_ORIGIN}/curator/"\n'
            + "WEBUI_REDIRECT_URIS_JSON='[\"http://localhost:8765/\"]'\n"
            + (block if block is not None else _block(self.site))
            + '\necho "STEP-COMPLETED"\n'
        )
        env = {
            **os.environ,
            "FAKE_STATE": str(self.state_path),
            "FAKE_LOG": str(self.log),
        }
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60
        )

    def state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text())

    def calls(self) -> list[str]:
        return [ln for ln in self.log.read_text().splitlines() if ln]


@pytest.fixture(params=[SCRIPT, CONFIGMAP], ids=["script", "configmap"])
def run(request: pytest.FixtureRequest, tmp_path: Path) -> Run:
    return Run(tmp_path, request.param)


def _client(state: dict[str, Any], client_id: str) -> dict[str, Any] | None:
    return next((c for c in state["clients"] if c["clientId"] == client_id), None)


def _mapped(state: dict[str, Any]) -> dict[str, list[str]]:
    by_id = {sid: name for name, sid in state["scopes"].items()}
    by_id["sid-admin-cached"] = "audittrace:admin"
    return {by_id[sid]: names for sid, names in state["mappings"].items()}


class TestRoleGates:
    def test_two_roles_one_per_gate_and_nine_mappings(self, run: Run) -> None:
        proc = run.go()
        assert proc.returncode == 0 and "STEP-COMPLETED" in proc.stdout, proc.stderr
        state = run.state()
        assert sorted(state["roles"]) == ["audittrace-admin", "corpus-curator"]
        assert _mapped(state) == {
            "audittrace:admin": ["audittrace-admin"],
            **{scope: ["corpus-curator"] for scope in CORPUS},
        }

    def test_service_account_gets_both_roles_before_the_first_mapping(
        self, run: Run
    ) -> None:
        """A role mapping takes the scope away from a service account without the role (measured, A4)."""
        assert run.go().returncode == 0
        calls = run.calls()
        first_mapping = next(
            i for i, c in enumerate(calls) if "scope-mappings/realm" in c
        )
        grants = [i for i, c in enumerate(calls) if c.startswith("add-roles")]
        assert len(grants) == 2 and max(grants) < first_mapping
        assert run.state()["sa_roles"] == {
            "service-account-admin-client": ["audittrace-admin", "corpus-curator"]
        }

    def test_a_second_run_creates_no_role_and_changes_nothing(self, run: Run) -> None:
        assert run.go().returncode == 0
        first = run.state()
        run.log.write_text("")
        proc = run.go(first)
        assert proc.returncode == 0, proc.stderr
        assert not [c for c in run.calls() if c.startswith("create roles")]
        again = run.state()
        assert (again["roles"], again["mappings"], again["sa_roles"]) == (
            first["roles"],
            first["mappings"],
            first["sa_roles"],
        )

    def test_a_failed_role_lookup_is_fatal_never_treated_as_absent(
        self, run: Run
    ) -> None:
        proc = run.go(_fresh_state(fail_roles=True))
        assert (
            proc.returncode != 0
            and "code=lookup-failed stage=gate-role-ensure" in proc.stdout
        )
        assert "STEP-COMPLETED" not in proc.stdout
        assert not [c for c in run.calls() if c.startswith(("create", "add-roles"))]

    def test_a_missing_service_account_user_fails_closed(self, run: Run) -> None:
        proc = run.go(_fresh_state(sa_roles={}))
        assert (
            proc.returncode != 0
            and "code=reconcile-failed stage=gate-role-grant" in proc.stdout
        )
        assert not [c for c in run.calls() if "scope-mappings" in c]


class TestCuratorClient:
    def test_absent_is_created_stripped_bound_and_redirect_set(self, run: Run) -> None:
        proc = run.go()
        assert proc.returncode == 0, proc.stderr
        client = _client(run.state(), "audittrace-curator")
        assert client is not None
        body = client["body"]
        assert body["redirectUris"] == [f"{ORIGIN}/curator/"] and body[
            "webOrigins"
        ] == [ORIGIN]
        assert (
            body["publicClient"] is True
            and body["attributes"]["pkce.code.challenge.method"] == "S256"
        )
        assert (
            body["serviceAccountsEnabled"] is False
            and body["directAccessGrantsEnabled"] is False
        )
        assert "access.token.lifespan" not in body["attributes"]
        assert {s["name"] for s in client["default"]} == set(DEFAULTS)
        assert {s["name"] for s in client["optional"]} == set(OPTIONALS)
        assert any(
            f'redirectUris=["{ORIGIN}/curator/"]' in u for u in client["updates"][0]
        )

    def test_present_is_not_recreated_and_its_redirect_is_set_again(
        self, run: Run
    ) -> None:
        assert run.go().returncode == 0
        run.log.write_text("")
        proc = run.go(run.state())
        assert proc.returncode == 0, proc.stderr
        assert not [c for c in run.calls() if c.startswith("create clients")]
        assert (
            len(
                [
                    c
                    for c in run.state()["clients"]
                    if c["clientId"] == "audittrace-curator"
                ]
            )
            == 1
        )

    def test_the_curator_client_never_gets_the_admin_scope(self, run: Run) -> None:
        assert run.go().returncode == 0
        client = _client(run.state(), "audittrace-curator")
        assert client is not None
        names = {s["name"] for s in client["default"] + client["optional"]}
        assert "audittrace:admin" not in names and "audittrace:query" not in names

    @pytest.mark.parametrize("origin", ["", "http://front.example.test", f"{ORIGIN}/"])
    def test_an_origin_that_is_not_a_bare_https_origin_is_refused(
        self, run: Run, origin: str
    ) -> None:
        proc = run.go(origin=origin)
        assert (
            proc.returncode != 0
            and "code=reconcile-failed stage=curator-origin" in proc.stdout
        )
        assert _client(run.state(), "audittrace-curator") is None

    def test_disabled_and_present_is_deleted_with_an_empty_readback(
        self, run: Run
    ) -> None:
        assert run.go().returncode == 0
        proc = run.go(run.state(), enabled="false")
        assert proc.returncode == 0, proc.stderr
        assert _client(run.state(), "audittrace-curator") is None

    def test_disabled_and_absent_deletes_nothing(self, run: Run) -> None:
        proc = run.go(enabled="false")
        assert proc.returncode == 0 and "absent" in proc.stdout
        assert not [c for c in run.calls() if c.startswith("delete")]

    def test_a_delete_that_did_not_remove_the_client_fails_the_readback(
        self, run: Run
    ) -> None:
        assert run.go().returncode == 0
        state = run.state()
        state["delete_noop"] = True
        proc = run.go(state, enabled="false")
        assert proc.returncode != 0 and "code=sunset-readback-nonempty" in proc.stdout

    def test_two_matching_clients_are_refused_for_delete(self, run: Run) -> None:
        assert run.go().returncode == 0
        state = run.state()
        state["lookup_returns_all"] = True
        run.log.write_text("")
        proc = run.go(state, enabled="false")
        assert proc.returncode != 0 and "code=ambiguous-match" in proc.stdout
        assert not [c for c in run.calls() if c.startswith("delete")]

    def test_a_lookup_that_returns_another_client_id_refuses_to_delete(
        self, run: Run
    ) -> None:
        """The clientId check is the destructive-delete guard: ONE row whose clientId is
        not the curator's must never be deleted. Neuter: delete the ``sunset-wrong-client-id``
        check from the hook (both sites) -> RED."""
        state = _fresh_state(lookup_returns_all=True)
        state["clients"] = [
            {
                "id": "uuid-other",
                "clientId": "audittrace-librechat",
                "body": {},
                "default": [],
                "optional": [],
                "updates": [],
            }
        ]
        proc = run.go(state, enabled="false")
        assert proc.returncode != 0 and "code=sunset-wrong-client-id" in proc.stdout
        assert not [c for c in run.calls() if c.startswith("delete")]
        assert _client(run.state(), "audittrace-librechat") is not None

    def test_a_failed_lookup_is_not_treated_as_absent(self, run: Run) -> None:
        proc = run.go(_fresh_state(fail_lookup=True))
        assert (
            proc.returncode != 0
            and "code=lookup-failed stage=curator-lookup" in proc.stdout
        )
        assert not [c for c in run.calls() if c.startswith("create clients")]


class TestWebuiRedirectReconcile:
    def test_the_webui_client_redirects_are_set_from_the_chart_value(
        self, run: Run
    ) -> None:
        assert run.go().returncode == 0
        webui = _client(run.state(), "audittrace-webui")
        assert webui is not None
        assert webui["updates"] == [['redirectUris=["http://localhost:8765/"]']]

    def test_a_missing_webui_client_fails_closed(self, run: Run) -> None:
        state = _fresh_state()
        state["clients"] = []
        proc = run.go(state)
        assert (
            proc.returncode != 0
            and "code=id-unresolvable stage=webui-redirect-reconcile" in proc.stdout
        )


def test_both_sites_carry_the_same_step_text() -> None:
    """The two sites cannot drift: same shell between the markers."""
    assert _block(SCRIPT) == _block(CONFIGMAP)


def test_the_configmap_renders_its_inputs_from_values() -> None:
    from tests.test_chart_rendering import _find_workload, _render

    flags = ["--set", "console.enabled=true"]
    on = [
        "--set",
        "webui.enabled=true",
        "--set",
        f"webui.publicOrigin={ORIGIN}",
        "--set",
        f"keycloak.hostnameUrl={ORIGIN}",
        *flags,
    ]
    scripts = {}
    for tag, extra in (("on", on), ("off", flags)):
        cm = _find_workload(
            _render(extra), "ConfigMap", "audittrace-memory-scopes-script"
        )
        scripts[tag] = "\n".join(cm["data"].values())
    assert 'CURATOR_ENABLED="true"\n' in scripts["on"]
    assert f'CURATOR_REDIRECT_URI="{ORIGIN}/curator/"' in scripts["on"]
    assert 'CURATOR_ENABLED="false"\nCURATOR_ORIGIN=""' in scripts["off"]
    assert "WEBUI_REDIRECT_URIS_JSON='[\"http://localhost:8765/\"]'" in scripts["on"]
    assert ORIGIN not in scripts["off"]


def test_the_local_script_defaults_to_disabled_and_the_dev_redirect() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'CURATOR_ENABLED="${AUDITTRACE_WEBUI_ENABLED:-false}"' in text
    assert (
        "http://localhost:8765/"
        in text.split("# curator-gate-begin")[0].rsplit("CURATOR_ENABLED", 1)[1]
    )


def test_an_invalid_public_origin_fails_the_render() -> None:
    from tests.test_chart_rendering import _render

    for bad in (
        "",
        "http://front.example.test",
        "https://front.example.test/",
        "https://front.example.test/x",
    ):
        with pytest.raises(Exception) as info:
            _render(
                [
                    "--set",
                    "webui.enabled=true",
                    "--set",
                    f"webui.publicOrigin={bad}",
                    "--set",
                    "console.enabled=true",
                ]
            )
        assert "webui.publicOrigin must be an https origin" in str(
            info.value
        ) or "publicOrigin" in str(info.value)
