"""IR-1: the corpus image scopes are bound OPTIONAL to ``audittrace-opencode``, gated by the realm
role ``corpus-curator`` (operator ruling 2026-12-29).

Why: there is no terminal login for the curator client (browser only), and the device-flow client
held no corpus scope, so the image intake's corpus tier could not be driven headlessly.

The gate is on the client SCOPE (a realm role mapped onto it), so it applies to every client that
offers it: a user without the role is issued a token without the scope. The bind therefore runs
only AFTER the hook has mapped the role (``set -e`` stops it otherwise), and the behavioural test
runs the WHOLE provisioner against the stateful fake kcadm to read that order and the holder.
"""

from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.test_acl_e2e_failure_diagnostics import (
    RunFullHarness,
    _listening_socket,
    _run_full_state,
)
from tests.test_chart_drift_guards import REPO_ROOT, _render, _rendered_realm_json
from tests.test_chart_drift_guards_acl_write import CONFIGMAP, SCRIPT
from tests.test_web_search_opencode_scope import (
    _created_by_script,
    _with_every_realm_client,
    _with_restricted,
)

OPENCODE = "audittrace-opencode"
ROLE = "corpus-curator"
READ, WRITE = "memory:corpus:images:read", "memory:corpus:images:write"
ARRAY = "CORPUS_IMAGE_OPENCODE_OPTIONAL_SCOPES"

SITES = pytest.mark.parametrize(
    "site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"]
)


def _dev_realm() -> dict[str, Any]:
    path = REPO_ROOT / "keycloak" / "realm-audittrace.json"
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _chart_realm() -> dict[str, Any]:
    return _rendered_realm_json(_render())


REALMS = pytest.mark.parametrize(
    "realm", [_dev_realm, _chart_realm], ids=["dev", "chart"]
)


@REALMS
def test_a_fresh_realm_offers_opencode_the_image_scopes_optionally(realm: Any) -> None:
    (client,) = [c for c in realm()["clients"] if c["clientId"] == OPENCODE]
    assert {READ, WRITE} <= set(client["optionalClientScopes"])
    assert not {READ, WRITE} & set(client["defaultClientScopes"])
    held = {
        s
        for s in client["optionalClientScopes"] + client["defaultClientScopes"]
        if s.startswith("memory:corpus:")
    }
    assert held == {READ, WRITE}, "no other corpus scope may reach the device client"


@REALMS
def test_a_fresh_realm_gates_the_image_scopes_by_the_curator_role(realm: Any) -> None:
    mapped = {
        m["clientScope"]: m["roles"]
        for m in realm()["scopeMappings"]
        if "clientScope" in m
    }
    assert (mapped.get(READ), mapped.get(WRITE)) == ([ROLE], [ROLE])


@SITES
def test_the_array_is_exactly_the_two_image_scopes(site: Path) -> None:
    match = re.search(
        rf"^\s*{ARRAY}=\((.*?)\)$", site.read_text(encoding="utf-8"), re.M | re.S
    )
    assert match is not None, f"{site.name}: {ARRAY} array missing"
    assert re.findall(r'"([^"]+)"', match.group(1)) == [READ, WRITE]


def _run(
    tmp_path: Path, site: Path, *, e2e_present: bool
) -> tuple[dict[str, Any], str]:
    """Run the whole provisioner; return the final fake realm state and its stdout."""
    state = _with_every_realm_client(
        _with_restricted(
            _run_full_state(scopes_present=False, e2e_present=e2e_present)
        ),
        _created_by_script(site, e2e_present),
    )
    server, port = _listening_socket()
    with closing(server):
        harness = RunFullHarness(tmp_path, site)
        proc = harness.run(state=state, tcp_port=port)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return dict(json.loads(harness.state_path.read_text(encoding="utf-8"))), proc.stdout


@pytest.mark.parametrize("e2e_present", [False, True], ids=["fresh", "provisioned"])
@SITES
def test_the_hook_binds_after_the_role_gate_and_only_to_opencode_and_admin(
    tmp_path: Path, site: Path, e2e_present: bool
) -> None:
    state, out = _run(tmp_path, site, e2e_present=e2e_present)
    for scope in (READ, WRITE):
        holders = sorted(
            (c["clientId"], kind)
            for c in state["clients"]
            for kind in ("default", "optional")
            if any(s["name"] == scope for s in c[kind])
        )
        # the curator client is flag-off here (CURATOR_ENABLED defaults to false)
        assert holders == [("admin-client", "optional"), (OPENCODE, "optional")]
        gate = f"✓ {scope} <- role {ROLE}"
        bind = f"✓ {OPENCODE} optional ← {scope}"
        assert gate in out, f"{scope} is bound without its role gate"
        assert bind in out
        assert out.index(gate) < out.index(bind), "bound before the role gate"
