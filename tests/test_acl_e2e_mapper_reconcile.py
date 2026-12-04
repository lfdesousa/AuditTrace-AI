"""The ACL E2E client's audience mapper pins ALL FIVE config keys and the one
Keycloak-defaults drift shape is reconciled (mirror of the session client).

Defect: on a freshly created client a newer Keycloak adds
``introspection.token.claim`` and ``userinfo.token.claim`` to the audience
mapper. The ACL verify pinned three keys and failed closed with
``unexpected-mapper-config:count=2 keys=introspection.token.claim,userinfo.token.claim``
on a healthy install. The session client already solved this ("pin all 5",
operator ruling): the create call sends all five keys, verify allows exactly
those five verbatim lines, and a NARROW reconcile fixes only the two defaulted
keys, once, followed by a full re-read that fails closed.

Runs the REAL step text of both sites (script and chart ConfigMap) against the
stateful fake ``kcadm`` of ``test_acl_e2e_provisioner_script`` extended with a
state-changing ``update``. Supersedes
``test_session_e2e_mapper_reconcile.py::test_the_acl_client_has_no_reconcile_path``.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from tests import test_acl_e2e_provisioner_script as base
from tests.test_acl_e2e_provisioner_script import REALM_DEFAULTS, _step_text
from tests.test_chart_drift_guards_acl_write import CONFIGMAP, SCRIPT

PINNED_FIVE = {
    "included.custom.audience": "audittrace-server",
    "id.token.claim": "false",
    "access.token.claim": "true",
    "introspection.token.claim": "true",
    "userinfo.token.claim": "false",
}
MAPPER_ID = "mapper-uuid-acl"
TWO_KEYS = ("introspection.token.claim", "userinfo.token.claim")

_UPDATE_HANDLER = """\
if cmd == "update":
    if state.get("update_noop"):
        sys.exit(0)
    parts = args[1].split("/")
    c = client(parts[1])
    m = next(x for x in c["mappers"] if x.get("id") == parts[-1])
    for i, a in enumerate(args):
        if a == "-s":
            mm = re.fullmatch(r'config\\."([^"]+)"="([^"]*)"', args[i + 1])
            assert mm, args[i + 1]
            m["config"][mm.group(1)] = mm.group(2)
    save()
    sys.exit(0)
sys.exit(0)  # anything else: logged only
"""
FAKE = base.FAKE_KCADM.replace(
    "import json, os, sys, uuid", "import json, os, re, sys, uuid"
)
assert "sys.exit(0)  # update / anything else: logged only" in FAKE
FAKE = FAKE.replace(
    "sys.exit(0)  # update / anything else: logged only\n", _UPDATE_HANDLER
)
# a real Keycloak assigns the mapper an id on create (the reconcile addresses it)
assert "dict(m, config=dict(" in FAKE
FAKE = FAKE.replace(
    "dict(m, config=dict(", 'dict(m, id="mapper-uuid-acl", config=dict('
)


class Run(base.Run):
    def __init__(self, tmp: Path, site: Path) -> None:
        super().__init__(tmp, site)
        self.fake.write_text(FAKE)
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)

    def updates(self) -> list[str]:
        return [c for c in self.calls() if c.startswith("update")]

    def mapper_config(self) -> dict[str, str]:
        client = self.state()["clients"][0]
        return dict(client["mappers"][0]["config"])


@pytest.fixture(params=[SCRIPT, CONFIGMAP], ids=["script", "configmap"])
def run(request: pytest.FixtureRequest, tmp_path: Path) -> Run:
    return Run(tmp_path, request.param)


def _client(config: dict[str, str], **over: Any) -> dict[str, Any]:
    state = base._pinned_client_state()
    state["mappers"][0]["id"] = MAPPER_ID
    state["mappers"][0]["config"] = dict(config)
    state.update(over)
    return state


def _without(*keys: str) -> dict[str, str]:
    return {k: v for k, v in PINNED_FIVE.items() if k not in keys}


class TestFiveKeysAreDeclaredAndVerified:
    def test_create_sends_all_five_keys(self, run: Run) -> None:
        proc = run.go(clients=[], **REALM_DEFAULTS)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert run.mapper_config() == PINNED_FIVE
        assert run.updates() == []
        assert "STEP-COMPLETED" in proc.stdout

    def test_verify_passes_with_exactly_the_five(self, run: Run) -> None:
        proc = run.go(clients=[_client(PINNED_FIVE)])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "verified equal to the pinned block" in proc.stdout
        assert "reconciled" not in proc.stdout
        assert run.mutating_calls() == []

    def test_a_sixth_key_fails_closed_naming_the_key_only(self, run: Run) -> None:
        planted = "PLANTED-SIXTH-VALUE-1a7"
        proc = run.go(clients=[_client({**PINNED_FIVE, "sixth.key": planted})])
        assert proc.returncode != 0
        assert "unexpected-mapper-config:count=1 keys=sixth.key" in proc.stderr
        assert planted not in proc.stdout + proc.stderr
        assert "STEP-COMPLETED" not in proc.stdout
        assert run.mutating_calls() == []

    def test_a_dropped_original_key_reports_the_count_of_five(self, run: Run) -> None:
        proc = run.go(clients=[_client(_without("id.token.claim"))])
        assert proc.returncode != 0
        assert "mapper-config-count:4" in proc.stderr
        assert run.mutating_calls() == []


class TestNarrowReconcile:
    def test_fresh_keycloak_shape_two_server_added_keys_is_reconciled(
        self, run: Run
    ) -> None:
        """The create call sends five keys; the server answers with its own
        two defaults (modelled by the fake) -> one update, then verified."""
        proc = run.go(
            clients=[],
            extra_mapper_config_on_create={
                "introspection.token.claim": "false",
                "userinfo.token.claim": "true",
            },
            **REALM_DEFAULTS,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (
            "acl-e2e: code=reconciled stage=mapper-config "
            "keys=introspection.token.claim,userinfo.token.claim"
        ) in proc.stdout
        assert len(run.updates()) == 1
        assert run.mapper_config() == PINNED_FIVE
        assert "STEP-COMPLETED" in proc.stdout

    @pytest.mark.parametrize(
        ("config", "keys"),
        [
            (_without(*TWO_KEYS), "introspection.token.claim,userinfo.token.claim"),
            (_without("introspection.token.claim"), "introspection.token.claim"),
            ({**PINNED_FIVE, "userinfo.token.claim": "true"}, "userinfo.token.claim"),
        ],
        ids=["legacy-three-keys", "intro-absent", "userinfo-wrong"],
    )
    def test_the_two_key_drift_is_reconciled_once_then_reverified(
        self, run: Run, config: dict[str, str], keys: str
    ) -> None:
        proc = run.go(clients=[_client(config)])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (
            f"acl-e2e: code=reconciled stage=mapper-config keys={keys}" in proc.stdout
        )
        updates = run.updates()
        assert len(updates) == 1
        assert f"protocol-mappers/models/{MAPPER_ID}" in updates[0]
        assert 'config."introspection.token.claim"="true"' in updates[0]
        assert 'config."userinfo.token.claim"="false"' in updates[0]
        assert run.mapper_config() == PINNED_FIVE
        assert "verified equal to the pinned block" in proc.stdout

    def test_a_third_unknown_key_fails_closed_without_update(self, run: Run) -> None:
        proc = run.go(
            clients=[
                _client(
                    {
                        **_without(*TWO_KEYS),
                        "lightweight.claim": "x",
                    }
                )
            ]
        )
        assert proc.returncode != 0
        assert "unexpected-mapper-config:count=1 keys=lightweight.claim" in proc.stderr
        assert "reconciled" not in proc.stdout
        assert run.updates() == []

    def test_a_defaulted_key_with_another_value_stays_closed_when_update_is_ineffective(
        self, run: Run
    ) -> None:
        proc = run.go(
            clients=[_client({**PINNED_FIVE, "userinfo.token.claim": "true"})],
            update_noop=True,
        )
        assert proc.returncode != 0
        assert "code=reconciled" in proc.stdout
        assert "code=drift" in proc.stderr
        assert "STEP-COMPLETED" not in proc.stdout
        assert len(run.updates()) == 1

    @pytest.mark.parametrize(
        "key", ["included.custom.audience", "id.token.claim", "access.token.claim"]
    )
    def test_no_reconcile_when_an_original_key_differs(
        self, run: Run, key: str
    ) -> None:
        proc = run.go(
            clients=[
                _client(
                    {**PINNED_FIVE, key: "other", "introspection.token.claim": "false"}
                )
            ]
        )
        assert proc.returncode != 0
        assert "reconciled" not in proc.stdout
        assert run.updates() == []

    def test_no_reconcile_when_anything_else_drifted(self, run: Run) -> None:
        client = _client(_without(*TWO_KEYS))
        client["optional"] = [{"id": "s-offline", "name": "offline_access"}]
        proc = run.go(clients=[client])
        assert proc.returncode != 0
        assert "unexpected-optional-scope" in proc.stderr
        assert "reconciled" not in proc.stdout
        assert run.updates() == []

    def test_logs_and_drift_lines_name_keys_never_values(self, run: Run) -> None:
        v1, v2 = "PLANTED-INTRO-VALUE-4be", "PLANTED-USER-VALUE-8d0"
        ok = run.go(
            clients=[
                _client(
                    {
                        **PINNED_FIVE,
                        "introspection.token.claim": v1,
                        "userinfo.token.claim": v2,
                    }
                )
            ]
        )
        assert ok.returncode == 0, ok.stdout + ok.stderr
        bad = run.go(
            clients=[_client({**PINNED_FIVE, "lightweight.claim": v1})],
        )
        assert bad.returncode != 0
        for stream in (ok.stdout, ok.stderr, bad.stdout, bad.stderr):
            assert v1 not in stream and v2 not in stream

    def test_the_reconcile_path_exists_and_only_for_the_two_key_shape(self) -> None:
        """Supersedes ``test_the_acl_client_has_no_reconcile_path``: the ACL
        step now HAS a reconcile, with the preconditions that confine it."""
        for path in (SCRIPT, CONFIGMAP):
            text = path.read_text(encoding="utf-8")
            acl = text[
                text.index("acl_e2e_verify() {") : text.index("SESSION_E2E_CLIENT_ID=")
            ]
            assert acl.count("acl_e2e_kc update") == 1, path.name
            assert '"${other_unexpected}" -eq 0' in acl, path.name
            assert '"${ACL_E2E_RECONCILED}" -eq 0' in acl, path.name
            assert acl.count('acl_e2e_verify "${uuid}"') == 1, path.name

    def test_the_acl_step_is_identical_in_script_and_configmap(self) -> None:
        script = _step_text(SCRIPT).splitlines()
        cm = _step_text(CONFIGMAP).splitlines()
        assert len(script) == len(cm)
        for a, b in zip(script, cm, strict=True):
            assert a.strip() == b.strip()


def test_the_pinned_json_and_both_realm_files_carry_the_five_keys() -> None:
    raw, pinned = base._pinned_json(SCRIPT)
    assert pinned["protocolMappers"][0]["config"] == PINNED_FIVE
    json.loads(raw)
