"""B6 WEB-SEARCH-AUDITED: the provisioning hook and the dev provisioner create, converge
and authorize the web search token-exchange audience client on an EXISTING realm.

Sibling of ``test_evidence_audience_hook.py``: the client block and Step 4d are run
VERBATIM from both sites (the dev provisioner script and the chart ConfigMap) under the
same small fake ``kcadm``; the pinned JSON is compared to the realm blocks and to
``bff.web_search_scopes``.

Neuters (each RED, then GREEN on restore): drop Step 4d; drop the strip; drop the bind;
drop a verify item; add ``audittrace:query`` to the pinned JSON in one site.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bff.config import Settings
from bff.web_search_scopes import WEB_SEARCH_SCOPES
from tests.test_chart_drift_guards_acl_write import (
    CONFIGMAP,
    SCRIPT,
    _client,
)
from tests.test_chart_drift_guards_session_e2e import _both_enabled
from tests.test_chat_audience_hook import Run

SEARCH = "audittrace-librechat-search"
SEARCH_SORTED = sorted(WEB_SEARCH_SCOPES)


def _pinned(path: Path) -> tuple[str, dict[str, Any]]:
    m = re.search(r"SRCH_AUD_CLIENT_JSON='(\{.*?\})'\n", path.read_text())
    assert m is not None, f"{path.name}: pinned SRCH_AUD_CLIENT_JSON not found"
    return m.group(1), json.loads(m.group(1))


def _block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index("SRCH_AUD_CLIENT_ID=")
    marker = 'srch_aud_verify "${SRCH_AUD_UUID}"\n'
    return text[start : text.rindex(marker) + len(marker)]


def _step4d(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index("TOKEN_EXCHANGE_SEARCH_TARGET_CLIENT=")
    marker = 'authorized to exchange for ${TOKEN_EXCHANGE_SEARCH_TARGET_CLIENT}"\n'
    return text[start : text.index(marker, start) + len(marker)]


def _state(**over: Any) -> dict[str, Any]:
    _raw, pinned = _pinned(SCRIPT)
    body = {
        k: v
        for k, v in pinned.items()
        if k not in ("defaultClientScopes", "optionalClientScopes", "protocolMappers")
    }
    client: dict[str, Any] = {
        "body": body,
        "default": [{"id": "s-" + n, "name": n} for n in SEARCH_SORTED],
        "optional": [],
        "mappers": ["aud-audittrace-server"],
    }
    client.update(over)
    return client


class SearchRun(Run):
    """The chat suite's rig, pointed at the web search block and its scopes."""

    def go(  # type: ignore[override]
        self, *, client: dict[str, Any] | None, block: str | None = None, **extra: Any
    ) -> subprocess.CompletedProcess[str]:
        extra.setdefault(
            "realm_scopes", [{"id": "s-" + s, "name": s} for s in SEARCH_SORTED]
        )
        return super().go(
            client=client,
            block=block if block is not None else _block(self.site),
            **extra,
        )


@pytest.fixture(params=[SCRIPT, CONFIGMAP], ids=["script", "configmap"])
def run(request: pytest.FixtureRequest, tmp_path: Path) -> SearchRun:
    return SearchRun(tmp_path, request.param)


class TestTheClientIsEnsuredOnAnExistingRealm:
    def test_an_absent_client_is_created_stripped_bound_and_verified(
        self, run: SearchRun
    ) -> None:
        proc = run.go(client=None)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "BLOCK-COMPLETED" in proc.stdout
        assert json.loads(run.created.read_text())["clientId"] == SEARCH
        final = run.final()
        assert sorted(s["name"] for s in final["default"]) == SEARCH_SORTED
        assert final["optional"] == []
        assert "verified equal to the pinned block" in proc.stdout

    def test_a_correct_client_is_verified_and_never_updated(
        self, run: SearchRun
    ) -> None:
        proc = run.go(client=_state())
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert run.calls("create") == []
        assert run.calls("update") == []

    def test_extra_default_and_optional_scopes_are_stripped_on_every_run(
        self, run: SearchRun
    ) -> None:
        planted = _state()
        planted["default"].append({"id": "s-q", "name": "audittrace:query"})
        planted["optional"].append({"id": "s-f", "name": "memory:files:read-own"})
        proc = run.go(client=planted)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        final = run.final()
        assert sorted(s["name"] for s in final["default"]) == SEARCH_SORTED
        assert final["optional"] == []
        assert "stripped unpinned default scope audittrace:query" in proc.stdout
        assert "stripped unpinned optional scope memory:files:read-own" in proc.stdout

    def test_a_missing_audit_default_is_bound_back(self, run: SearchRun) -> None:
        short = _state()
        short["default"] = []
        proc = run.go(client=short)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert sorted(s["name"] for s in run.final()["default"]) == SEARCH_SORTED

    @pytest.mark.parametrize(
        "flag", ["fullScopeAllowed", "publicClient", "serviceAccountsEnabled"]
    )
    def test_a_drifted_flag_fails_closed_and_is_never_updated(
        self, run: SearchRun, flag: str
    ) -> None:
        drifted = _state()
        drifted["body"][flag] = not drifted["body"][flag]
        proc = run.go(client=drifted)
        assert proc.returncode != 0
        assert "code=drift" in proc.stdout
        assert f'missing:"{flag}"' in proc.stdout
        assert "BLOCK-COMPLETED" not in proc.stdout
        assert run.calls("update") == []

    @pytest.mark.parametrize(
        ("kind", "name", "expected"),
        [
            ("optional", "memory:files:read-own", "unexpected-optional-scope:count=1"),
            ("default", "audittrace:query", "unexpected-default-scope:count=1"),
        ],
    )
    def test_verify_refuses_an_extra_scope_the_strip_failed_to_remove(
        self, run: SearchRun, kind: str, name: str, expected: str
    ) -> None:
        planted = _state()
        planted[kind].append({"id": "s-x", "name": name})
        proc = run.go(client=planted, delete_noop=True)
        assert proc.returncode != 0
        assert "code=drift" in proc.stdout
        assert expected in proc.stdout
        assert "BLOCK-COMPLETED" not in proc.stdout

    def test_an_extra_mapper_fails_closed(self, run: SearchRun) -> None:
        proc = run.go(client=_state(mappers=["aud-audittrace-server", "roles"]))
        assert proc.returncode != 0
        assert "unexpected-mapper:count=1" in proc.stdout

    def test_a_missing_mapper_fails_closed(self, run: SearchRun) -> None:
        proc = run.go(client=_state(mappers=[]))
        assert proc.returncode != 0
        assert "mapper-count:0" in proc.stdout

    def test_a_lost_authorized_source_attribute_fails_closed(
        self, run: SearchRun
    ) -> None:
        drifted = _state()
        drifted["body"]["attributes"] = {}
        proc = run.go(client=drifted)
        assert proc.returncode != 0
        assert "token-exchange.authorized-source-client" in proc.stdout

    def test_two_matching_clients_are_refused(self, run: SearchRun) -> None:
        proc = run.go(client=_state(), clients=[{"id": "uuid-other"}])
        assert proc.returncode != 0
        assert "code=ambiguous-match" in proc.stdout
        assert run.calls("update") == []

    def test_the_audit_scope_absent_from_the_realm_fails_closed(
        self, run: SearchRun
    ) -> None:
        """audittrace:web_search is realm-defined (never created by the script): an
        absent one must stop the block, never bind a partial set."""
        proc = run.go(client=_state(), realm_scopes=[])
        assert proc.returncode != 0
        assert "code=id-unresolvable" in proc.stdout
        assert "BLOCK-COMPLETED" not in proc.stdout


class TestStep4dAuthorizesTheSourceClientForTheSearchAudience:
    @staticmethod
    def _harness(site: Path, *, missing: bool) -> str:
        return (
            "set -euo pipefail\n"
            'REALM="audittrace"\n'
            'TOKEN_EXCHANGE_SOURCE_CLIENT="audittrace-librechat-bff"\n'
            'REALM_MGMT_UUID="fake-uuid-realm-management"\n'
            'TOKEN_EXCHANGE_POLICY_ID="fake-policy-id"\n'
            "find_client_id() {\n"
            f'  if [[ "{int(missing)}" == "1" && "$1" == "{SEARCH}" ]]; then return 1; fi\n'
            '  echo "fake-uuid-$1"\n'
            "}\n"
            "acl_e2e_kc() {\n"
            '  echo "$*" >> "${FAKE_LOG}"\n'
            '  case "$1 $2" in\n'
            '    "get clients/"*"/management/permissions")\n'
            '      printf \'{\\n  "scopePermissions" : {\\n    "token-exchange" : "srch-perm-id"\\n  }\\n}\\n\' ;;\n'
            "  esac\n"
            "}\n" + _step4d(site)
        )

    def _run(
        self, tmp_path: Path, site: Path, *, missing: bool = False
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        log = tmp_path / "calls.log"
        log.write_text("")
        proc = subprocess.run(
            ["bash", "-c", self._harness(site, missing=missing)],
            capture_output=True,
            text=True,
            env={**os.environ, "FAKE_LOG": str(log)},
            timeout=60,
        )
        return proc, log.read_text().splitlines()

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_the_web_search_audience_permission_gets_the_same_policy(
        self, tmp_path: Path, site: Path
    ) -> None:
        proc, calls = self._run(tmp_path, site)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (
            f"update clients/fake-uuid-{SEARCH}/management/permissions -r audittrace -s enabled=true"
            in calls
        )
        assert any(
            c.startswith(
                "update clients/fake-uuid-realm-management/authz/resource-server/"
                "permission/scope/srch-perm-id"
            )
            and 'policies=["fake-policy-id"]' in c
            for c in calls
        ), calls
        assert "authorized to exchange for audittrace-librechat-search" in proc.stdout

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_a_missing_web_search_client_fails_closed_before_any_update(
        self, tmp_path: Path, site: Path
    ) -> None:
        proc, calls = self._run(tmp_path, site, missing=True)
        assert proc.returncode == 1
        assert "not found" in proc.stderr
        assert calls == []

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_step4d_sits_beside_step4b_inside_the_guarded_window(
        self, site: Path
    ) -> None:
        text = site.read_text(encoding="utf-8")
        assert text.index("TOKEN_EXCHANGE_CHAT_TARGET_CLIENT=") < text.index(
            "TOKEN_EXCHANGE_SEARCH_TARGET_CLIENT="
        )
        assert text.index("TOKEN_EXCHANGE_SEARCH_TARGET_CLIENT=") < text.index(
            "memory-scopes provisioning complete"
        )

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_step4d_runs_after_the_web_search_client_is_ensured(
        self, site: Path
    ) -> None:
        text = site.read_text(encoding="utf-8")
        assert text.index('srch_aud_verify "${SRCH_AUD_UUID}"') < text.index(
            "TOKEN_EXCHANGE_SEARCH_TARGET_CLIENT="
        )


class TestTheTwoSitesAndTheRealmsAgree:
    def test_pinned_json_is_byte_identical_in_both_sites(self) -> None:
        assert _pinned(SCRIPT)[0] == _pinned(CONFIGMAP)[0]

    @pytest.mark.parametrize("which", [0, 1], ids=["dev-realm", "chart-render"])
    def test_pinned_json_equals_the_realm_block(self, which: int) -> None:
        pinned = _pinned(SCRIPT)[1]
        assert _client(_both_enabled()[which][1], SEARCH) == pinned

    def test_pinned_defaults_are_exactly_the_bff_web_search_scopes(self) -> None:
        pinned = _pinned(SCRIPT)[1]
        assert tuple(pinned["defaultClientScopes"]) == WEB_SEARCH_SCOPES
        assert pinned["optionalClientScopes"] == []
        assert pinned["fullScopeAllowed"] is False

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_the_hook_scope_array_and_audience_constants(self, site: Path) -> None:
        text = site.read_text(encoding="utf-8")
        arr = re.search(r"^\s*SRCH_AUD_DEFAULT_SCOPES=\((.*?)\)$", text, re.M)
        assert arr is not None
        assert re.findall(r'"([^"]+)"', arr.group(1)) == list(WEB_SEARCH_SCOPES)
        for name in ("SRCH_AUD_CLIENT_ID", "TOKEN_EXCHANGE_SEARCH_TARGET_CLIENT"):
            m = re.search(rf'{name}="([^"]+)"', text)
            assert m is not None and m.group(1) == SEARCH, name

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_the_web_search_scopes_are_bound_as_default_to_the_web_search_audience(
        self, site: Path
    ) -> None:
        text = site.read_text(encoding="utf-8")
        assert re.search(
            r'for SCOPE in "\$\{SRCH_AUD_DEFAULT_SCOPES\[@\]\}"; do\s*\n'
            r'\s*srch_aud_resolve_scope "\$\{SCOPE\}"\s*\n'
            r'\s*bind_scope "\$\{SRCH_AUD_CLIENT_ID\}" "\$\{SCOPE\}" "default"',
            text,
        )

    def test_the_bff_default_audience_is_the_hooked_client(self) -> None:
        assert (
            Settings(exchange_client_secret="x").web_search_exchange_audience == SEARCH  # noqa: S106
        )

    def test_the_chat_audience_block_is_untouched(self) -> None:
        """Nothing may change the chat client: its pinned JSON still names the
        six chat scopes and no ``audittrace:web_search``."""
        text = SCRIPT.read_text(encoding="utf-8")
        m = re.search(r"CHAT_AUD_CLIENT_JSON='(\{.*?\})'\n", text)
        assert m is not None
        chat = json.loads(m.group(1))
        assert "audittrace:web_search" not in chat["defaultClientScopes"]
        assert len(chat["defaultClientScopes"]) == 6


class TestTheSearchScopeIsBoundOnlyWhereItBelongs:
    """The hook is the path that grants scopes on an EXISTING realm (the realm JSON is only
    imported on a first run), so the SC-09 rule "never on ``audittrace-restricted``" must be
    held here too, in both sites.

    Neuters (each alone, restored): add ``bind_scope "audittrace-restricted" "${SCOPE}"
    "default"`` to the ``SRCH_SCOPES`` bind loop in either site -> the loop-set test RED; bind
    the audience's scope to another client in its loop -> the audience-loop test RED; add a
    second ``SRCH_SCOPES`` bind loop -> the one-loop test RED.
    """

    _LOOP = re.compile(
        r'^[ ]*for SCOPE in "\$\{(?P<arr>SRCH_SCOPES|SRCH_AUD_DEFAULT_SCOPES)\[@\]\}"; do\n'
        r"(?P<body>.*?)^\s*done\n",
        re.M | re.S,
    )

    def _loops(self, site: Path, array: str) -> list[str]:
        text = site.read_text(encoding="utf-8")
        return [
            m.group("body")
            for m in self._LOOP.finditer(text)
            if m.group("arr") == array
        ]

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_the_scope_loop_binds_exactly_the_console_client(self, site: Path) -> None:
        loops = self._loops(site, "SRCH_SCOPES")
        assert len(loops) == 1, f"{site.name}: expected ONE SRCH_SCOPES bind loop"
        clients = re.findall(r'bind_scope "([^"]+)"', loops[0])
        assert clients == ["audittrace-librechat"], clients
        assert "audittrace-restricted" not in loops[0]
        assert 'bind_scope "audittrace-librechat" "${SCOPE}" "default"' in loops[0]

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_the_audience_loop_binds_exactly_the_search_client(
        self, site: Path
    ) -> None:
        loops = self._loops(site, "SRCH_AUD_DEFAULT_SCOPES")
        assert len(loops) == 1, site.name
        clients = re.findall(r'bind_scope "([^"]+)"', loops[0])
        assert clients == ["${SRCH_AUD_CLIENT_ID}"], clients

    @pytest.mark.parametrize("site", [SCRIPT, CONFIGMAP], ids=["script", "configmap"])
    def test_no_other_bind_names_a_search_scope_or_the_restricted_client(
        self, site: Path
    ) -> None:
        text = site.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "bind_scope" in line and "audittrace:web_search" in line:
                raise AssertionError(
                    f"{site.name}: a literal bind of the search scope: {line}"
                )
