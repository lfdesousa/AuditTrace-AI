"""The bootstrap / verify scripts put no secret on ANY argv.

Round 6's reviewer reproduced the same exposure past ``setup-vault.sh``: the next
line of ``make k8s-bootstrap-secrets`` (``setup-memory-scopes.sh``) and
``make verify-deploy`` (``post-deploy-verify.sh``) still carried the Vault root
token and the Keycloak admin password on a ``kubectl exec`` argv, and the old
guard only watched ``kubectl``. Here EVERY external command a script runs is
recorded (``tests/_argv_recorder.py``: a PATH holding only recording shims, an
unknown command fails the run, an absolute-path command is refused statically) and
the same leak check covers all of them plus stdout and stderr.

Positive controls: the secrets DO appear on the recorded stdin of the call that
needs them (so the check is not vacuous). Falsifiability: each neuter restores one
removed behaviour in a copy of the script and must turn the leak check RED.
Mocks: ``kubectl``, ``helm`` and ``curl`` are fake PATH shims (no cluster, no
network); every other command is the real tool behind a recording shim.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests._argv_recorder import Run, bypass_shapes, leaks, run_script

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCOPES = SCRIPTS / "setup-memory-scopes.sh"
VERIFY = SCRIPTS / "post-deploy-verify.sh"

TOKEN = "hvs.FAKE-ROOT-TOKEN-0123456789abcdef"
KC_PW = 'kc-admin-FAKE-pw-Zq7-with"quote\\and$dollar'
BEARER = "eyJhbGciOiJSUzI1NiJ9.FAKE-ADMIN-BEARER-0123456789.sig"
APP_JWT = "eyJhbGciOiJSUzI1NiJ9.FAKE-APP-JWT-0123456789abcdef.sig"
REDIS_PW = "redis-FAKE-pw-0123456789"
SECRETS = [TOKEN, KC_PW, BEARER, APP_JWT, REDIS_PW]

POD_TEMPLATE_LINE = (
    "VAULT_POD_SH='IFS= read -r VAULT_TOKEN && export VAULT_TOKEN && "
    'exec vault "$@"\'\n'
)

# --------------------------------------------------------------------------- #
# setup-memory-scopes.sh
# --------------------------------------------------------------------------- #

#: Fake ``kubectl`` for the provisioner: the Keycloak pod exists, the in-cluster
#: Vault lookup answers the admin password, ``config credentials`` succeeds and
#: every LATER kcadm call fails (the script stops right after authentication; the
#: credential handling is what is under test).
_SCOPES_KUBECTL = r"""
case "$*" in
  *"get pod"*"component=keycloak"*) echo kc-pod-0 ;;
  *"get pod audittrace-vault-0"*) ;;
  *" exec -i audittrace-vault-0 "*) printf '%s' "${KC_PW}" ;;
  *"kcadm.sh config credentials"*) ;;
  *"kcadm.sh"*) exit 1 ;;
esac
"""
SCOPES_PASSTHROUGH = ("awk", "cat", "date", "mktemp", "rm", "sed", "timeout", "tr")


def _run_scopes(tmp_path: Path, text: str | None = None) -> Run:
    return run_script(
        tmp_path,
        text if text is not None else SCOPES.read_text(),
        script_name="setup-memory-scopes.sh",
        passthrough=SCOPES_PASSTHROUGH,
        fakes={"kubectl": _SCOPES_KUBECTL},
        capture_stdin=("kubectl",),
        env={"VAULT_TOKEN": TOKEN, "KC_PW": KC_PW},
    )


@pytest.fixture(scope="module")
def scopes_run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    return _run_scopes(tmp_path_factory.mktemp("scopes"))


def _kubectl_with(run: Run, needle: str) -> list:
    return [c for c in run.calls if c.name == "kubectl" and needle in " ".join(c.argv)]


class TestSetupMemoryScopes:
    def test_it_ran_past_the_authentication_step(self, scopes_run: Run) -> None:
        assert scopes_run.unknown == [], scopes_run.unknown
        assert _kubectl_with(scopes_run, "kcadm.sh config credentials")

    def test_every_external_command_is_declared_and_none_is_an_absolute_path(
        self, scopes_run: Run
    ) -> None:
        assert bypass_shapes(SCOPES.read_text()) == []
        used = {c.name for c in scopes_run.calls}
        assert {"kubectl", "timeout", "mktemp"} <= used

    def test_no_secret_is_on_any_argv_or_in_any_output(self, scopes_run: Run) -> None:
        assert leaks(scopes_run, [TOKEN, KC_PW]) == []

    def test_the_vault_token_is_the_first_stdin_line_of_the_in_pod_lookup(
        self, scopes_run: Run
    ) -> None:
        lookup = _kubectl_with(scopes_run, "audittrace-vault-0")
        execs = [c for c in lookup if "exec" in c.argv]
        assert len(execs) == 1
        assert (execs[0].stdin or "").split("\n", 1)[0] == TOKEN
        assert execs[0].argv[-4:-1] == ["vault", "kv", "get"] or "kv" in execs[0].argv
        assert "sh" in execs[0].argv and "-c" in execs[0].argv

    def test_the_admin_password_reaches_kcadm_on_stdin_and_no_password_flag_exists(
        self, scopes_run: Run
    ) -> None:
        auth = _kubectl_with(scopes_run, "kcadm.sh config credentials")
        assert len(auth) == 1
        assert "--password" not in auth[0].argv
        assert auth[0].stdin == KC_PW + "\n"

    def test_the_pod_template_is_pinned_to_its_exact_text(self) -> None:
        assert POD_TEMPLATE_LINE in SCOPES.read_text()

    def test_neuter_the_token_back_on_the_exec_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = SCOPES.read_text()
        old = (
            "printf '%s\\n' \"${VAULT_TOKEN}\" \\\n"
            '                                   | kubectl -n "${NAMESPACE}" exec -i '
            '"${RELEASE}-vault-0" -- \\\n'
            '                                       sh -c "${VAULT_POD_SH}" vault \\\n'
        )
        assert old in text
        neutered = text.replace(
            old,
            'kubectl -n "${NAMESPACE}" exec -i "${RELEASE}-vault-0" -- \\\n'
            '                                       env "VAULT_TOKEN=${VAULT_TOKEN}" \\\n',
        )
        found = leaks(_run_scopes(tmp_path, neutered), [TOKEN])
        assert any("kubectl argv" in f for f in found), found

    def test_neuter_the_password_back_on_the_kcadm_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = SCOPES.read_text()
        old = '    --user admin >/dev/null\n} <<<"${KEYCLOAK_ADMIN_PASSWORD}"'
        assert old in text
        neutered = text.replace(
            old,
            '    --user admin --password "${KEYCLOAK_ADMIN_PASSWORD}" >/dev/null\n}',
        )
        found = leaks(_run_scopes(tmp_path, neutered), [KC_PW])
        assert any("argv" in f for f in found), found

    def test_neuter_the_token_on_a_host_python3_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        """V5b-shaped: a secret on a HOST process's argv (not kubectl)."""
        text = SCOPES.read_text()
        anchor = "require_cmd kubectl\n"
        assert anchor in text
        neutered = text.replace(anchor, anchor + 'sed -n 1p <<<x "${VAULT_TOKEN}"\n')
        found = leaks(_run_scopes(tmp_path, neutered), [TOKEN])
        assert any("sed argv" in f for f in found), found

    def test_neuter_an_absolute_path_command_is_refused_statically(self) -> None:
        """V6-shaped: /usr/bin/printf bypasses the PATH shims."""
        text = SCOPES.read_text().replace(
            "require_cmd kubectl\n",
            "require_cmd kubectl\n/usr/bin/printf '%s' \"${VAULT_TOKEN}\"\n",
            1,
        )
        assert bypass_shapes(text) == ["/usr/bin/printf"]

    def test_neuter_an_extra_in_pod_command_is_refused_by_the_pin(self) -> None:
        """V7-shaped: an extra in-pod command carrying the token."""
        text = SCOPES.read_text().replace(
            "export VAULT_TOKEN && exec vault",
            'export VAULT_TOKEN && echo "$VAULT_TOKEN" && exec vault',
        )
        assert POD_TEMPLATE_LINE not in text


# --------------------------------------------------------------------------- #
# post-deploy-verify.sh
# --------------------------------------------------------------------------- #

#: Fake ``kubectl`` for the verifier. Answers just enough for checks 9, 10, 11, 14
#: and the layer-content check to REACH their credential-bearing calls.
_VERIFY_KUBECTL = r"""
case "$*" in
  *"get pods -o name"*) echo pod/x ;;
  *"get pods --no-headers"*) ;;
  *"get pod"*"component=memory-server"*) echo ms-0 ;;
  *"get pod"*"containerStatuses"*) printf true ;;
  *"get configmap"*"realm\\.json"*) echo '{"clients":[{"clientId":"c1","defaultClientScopes":["a:b"],"optionalClientScopes":[]}],"identityProviders":[]}' ;;
  *"get configmap"*"memory-scopes-script"*) echo 'SCOPES=(
  "a:b"
)' ;;
  *"get configmap"*go-template*) printf 'p1.hcl\nrole-r1.env\n' ;;
  *"get configmap"*) echo '{}' ;;
  *"get secret"*redis*) printf '%s' "${REDIS_PW_B64}" ;;
  *"get secret"*keycloak*) ;;
  *" exec -i audittrace-vault-0 "*)
    case "$*" in
      *"kv get"*) printf '%s' "${REDIS_PW}" ;;
      *"list -format=json sys/policies/acl"*) echo '["p1"]' ;;
      *"list -format=json auth/kubernetes/role"*) echo '["r1"]' ;;
    esac ;;
  *" exec -i ms-0 "*"openid-connect/token"*) echo "{\"access_token\": \"${BEARER}\"}" ;;
  *" exec -i ms-0 "*"clients?clientId"*) echo '[{"id":"u1"}]' ;;
  *" exec -i ms-0 "*) echo '[]' ;;
esac
"""
_VERIFY_HELM = r"""echo '{"info":{"status":"deployed"}}'"""
_VERIFY_CURL = r"""
case "$*" in
  *"/memory/"*) : ;;
esac
exit 22
"""
VERIFY_PASSTHROUGH = (
    "awk",
    "base64",
    "comm",
    "cut",
    "date",
    "dirname",
    "grep",
    "head",
    "jq",
    "mktemp",
    "rm",
    "sed",
    "sort",
    "tail",
    "tr",
)


def _run_verify(tmp_path: Path, text: str | None = None) -> Run:
    import base64

    return run_script(
        tmp_path,
        text if text is not None else VERIFY.read_text(),
        script_name="post-deploy-verify.sh",
        passthrough=VERIFY_PASSTHROUGH,
        fakes={
            "kubectl": _VERIFY_KUBECTL,
            "helm": _VERIFY_HELM,
            "curl": _VERIFY_CURL,
        },
        capture_stdin=("kubectl", "curl"),
        env={
            "VAULT_TOKEN": TOKEN,
            "KEYCLOAK_ADMIN_PASSWORD": KC_PW,
            "AUDITTRACE_TOKEN": APP_JWT,
            "BEARER": BEARER,
            "REDIS_PW": REDIS_PW,
            "REDIS_PW_B64": base64.b64encode(REDIS_PW.encode()).decode(),
            "HOME": str(tmp_path),
        },
        files={"idp-drift-check.sh": (SCRIPTS / "idp-drift-check.sh").read_text()},
    )


@pytest.fixture(scope="module")
def verify_run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    return _run_verify(tmp_path_factory.mktemp("verify"))


class TestPostDeployVerify:
    def test_the_script_reached_every_credential_bearing_call(
        self, verify_run: Run
    ) -> None:
        assert verify_run.unknown == [], verify_run.unknown
        kubectl_text = [
            " ".join(c.argv) for c in verify_run.calls if c.name == "kubectl"
        ]
        assert any(
            "audittrace-vault-0" in t and "policies/acl" in t for t in kubectl_text
        )
        assert any("audittrace-vault-0" in t and "kv get" in t for t in kubectl_text)
        assert any("openid-connect/token" in t for t in kubectl_text)
        assert any("clients?clientId" in t for t in kubectl_text)

    def test_every_external_command_is_declared_and_none_is_an_absolute_path(
        self, verify_run: Run
    ) -> None:
        assert bypass_shapes(VERIFY.read_text()) == []
        assert {"kubectl", "jq", "grep"} <= {c.name for c in verify_run.calls}

    def test_no_secret_is_on_any_argv_or_in_any_output(self, verify_run: Run) -> None:
        assert leaks(verify_run, SECRETS) == []

    def test_every_vault_call_carries_the_token_as_the_first_stdin_line(
        self, verify_run: Run
    ) -> None:
        vault = [
            c
            for c in verify_run.calls
            if c.name == "kubectl"
            and "audittrace-vault-0" in c.argv
            and "exec" in c.argv
        ]
        assert len(vault) == 3  # two lists (check 9) and one kv get (check 10)
        for call in vault:
            assert (call.stdin or "").split("\n", 1)[0] == TOKEN

    def test_the_admin_password_and_bearer_travel_as_a_curl_config_on_stdin(
        self, verify_run: Run
    ) -> None:
        tokens = [
            c
            for c in verify_run.calls
            if c.name == "kubectl" and any("openid-connect/token" in a for a in c.argv)
        ]
        assert tokens, "no admin-token call"
        for call in tokens:
            assert "-K" in call.argv and "-" in call.argv
            assert call.stdin is not None
            assert call.stdin.startswith('data-urlencode = "password=')
            # the password round-trips through curl's config quoting
            cfg_value = call.stdin.split("password=", 1)[1].rsplit('"', 1)[0]
            assert cfg_value.replace('\\"', '"').replace("\\\\", "\\") == KC_PW
        bearer_calls = [
            c
            for c in verify_run.calls
            if c.name == "kubectl" and any("clients?clientId" in a for a in c.argv)
        ]
        assert bearer_calls
        for call in bearer_calls:
            assert call.stdin == f'header = "Authorization: Bearer {BEARER}"\n'

    def test_the_pod_template_is_pinned_to_its_exact_text(self) -> None:
        assert POD_TEMPLATE_LINE in VERIFY.read_text()

    def test_neuter_the_vault_token_back_on_the_exec_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = VERIFY.read_text()
        old = (
            "    printf '%s\\n' \"${VAULT_TOKEN}\" \\\n"
            '        | kubectl $KUBECONFIG_FLAG -n "$NAMESPACE" exec -i "$vault_pod" -- \\\n'
            '            sh -c "${VAULT_POD_SH}" vault "$@"\n'
        )
        assert old in text
        neutered = text.replace(
            old,
            '    kubectl $KUBECONFIG_FLAG -n "$NAMESPACE" exec -i "$vault_pod" -- \\\n'
            '        env "VAULT_TOKEN=${VAULT_TOKEN}" vault "$@"\n',
        )
        found = leaks(_run_verify(tmp_path, neutered), [TOKEN])
        assert any("kubectl argv" in f for f in found), found

    def test_neuter_the_bearer_back_on_the_curl_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = VERIFY.read_text()
        old = (
            '    printf \'header = "Authorization: Bearer %s"\\n\' "$(curl_cfg_quote "$tok")" \\\n'
            '        | kubectl $KUBECONFIG_FLAG -n "$NAMESPACE" exec -i "$ms_pod" \\\n'
            '            -c memory-server -- curl -s --max-time 15 -K - "$@" 2>/dev/null || true\n'
        )
        assert old in text
        neutered = text.replace(
            old,
            '    kubectl $KUBECONFIG_FLAG -n "$NAMESPACE" exec -i "$ms_pod" \\\n'
            "        -c memory-server -- curl -s --max-time 15 \\\n"
            '        -H "Authorization: Bearer $tok" "$@" 2>/dev/null || true\n',
        )
        found = leaks(_run_verify(tmp_path, neutered), [BEARER])
        assert any("kubectl argv" in f for f in found), found

    def test_neuter_the_admin_password_back_on_the_in_pod_curl_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = VERIFY.read_text()
        old = 'printf \'data-urlencode = "password=%s"\\n\' "$(curl_cfg_quote "$1")" \\\n        | kubectl'
        assert old in text
        neutered = text.replace(old, "kubectl")
        neutered = neutered.replace(
            "-c memory-server -- curl -s --max-time 15 -K - \\\n            -X POST",
            '-c memory-server -- curl -s --max-time 15 --data-urlencode "password=$1" \\\n            -X POST',
        )
        found = leaks(_run_verify(tmp_path, neutered), [KC_PW])
        assert any("kubectl argv" in f for f in found), found

    def test_neuter_the_app_token_back_on_the_host_curl_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = VERIFY.read_text()
        old = '        | curl -K - "$@"\n'
        assert old in text
        neutered = text.replace(
            old, '        | curl -H "Authorization: Bearer $tok" "$@"\n'
        )
        found = leaks(_run_verify(tmp_path, neutered), [APP_JWT])
        assert any("curl argv" in f for f in found), found


# --------------------------------------------------------------------------- #
# setup-idp-federation.sh / export-idp-federation.sh (kcadm admin credentials)
# --------------------------------------------------------------------------- #

IDP_SECRET = "idp-client-FAKE-secret-0123456789"
_KCADM_KUBECTL = r"""
case "$*" in
  *"get pod"*) echo kc-pod-0 ;;
  *"kcadm.sh get identity-provider/instances"*) echo '[]' ;;
esac
"""
_DISCOVERY_CURL = r"""
echo '{"issuer":"https://i.example","authorization_endpoint":"https://i.example/a","token_endpoint":"https://i.example/t","userinfo_endpoint":"https://i.example/u","jwks_uri":"https://i.example/j"}'
"""
KCADM_PASSTHROUGH = (
    "cat",
    "date",
    "dirname",
    "grep",
    "jq",
    "mktemp",
    "python3",
    "rm",
    "sed",
    "tr",
)


#: export-idp-federation.sh runs ``"${PYTHON}" -m scripts.deploy.idp_export`` twice
#: (payload, then --patch-into). Under the run PYTHON falls back to ``python3``, which
#: is a recording FAKE here: it answers an empty payload, so the run reaches both calls.
_IDP_EXPORT_PYTHON = r"""
echo '{"identityProviders":[],"identityProviderMappers":[]}'
"""
#: the two committed realm files the export script requires under REPO_ROOT
_REALM_FILES = (
    "keycloak/realm-audittrace.json",
    "charts/audittrace/files/realm-audittrace.json",
)


def _run_kcadm_script(tmp_path: Path, name: str, text: str | None = None) -> Run:
    path = SCRIPTS / name
    fakes = {"kubectl": _KCADM_KUBECTL, "curl": _DISCOVERY_CURL}
    passthrough: tuple[str, ...] = KCADM_PASSTHROUGH
    script_name = name
    files: dict[str, str] = {}
    if name == "export-idp-federation.sh":
        # REPO_ROOT is the script's parent dir: place the script under scripts/ and
        # the realm files under the run root, so the run gets past the realm check.
        (tmp_path / "scripts").mkdir()
        for rel in _REALM_FILES:
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            files[rel] = "{}\n"
        script_name = f"scripts/{name}"
        fakes["python3"] = _IDP_EXPORT_PYTHON
        passthrough = tuple(c for c in KCADM_PASSTHROUGH if c != "python3")
    return run_script(
        tmp_path,
        text if text is not None else path.read_text(),
        script_name=script_name,
        files=files,
        passthrough=passthrough,
        fakes=fakes,
        capture_stdin=("kubectl",),
        env={
            "KEYCLOAK_ADMIN_PASSWORD": KC_PW,
            "IDP_TYPE": "oidc-generic",
            "IDP_ALIAS": "acme",
            "IDP_DISCOVERY_URL": "https://i.example/.well-known/openid-configuration",
            "IDP_CLIENT_ID": "cid",
            "IDP_CLIENT_SECRET": IDP_SECRET,
        },
    )


@pytest.mark.parametrize(
    "name", ["setup-idp-federation.sh", "export-idp-federation.sh"]
)
class TestKcadmAdminScripts:
    def test_the_password_reaches_kcadm_on_stdin_and_no_secret_is_on_any_argv(
        self, tmp_path: Path, name: str
    ) -> None:
        run = _run_kcadm_script(tmp_path, name)
        assert run.unknown == [], run.unknown
        auth = [
            c
            for c in run.calls
            if c.name == "kubectl" and "config" in c.argv and "credentials" in c.argv
        ]
        assert len(auth) == 1, run.stdout + run.stderr
        assert "--password" not in auth[0].argv
        assert auth[0].stdin == KC_PW + "\n"
        assert leaks(run, [KC_PW, IDP_SECRET]) == []
        if name == "export-idp-federation.sh":
            # ``"${PYTHON}"`` is the one allow-listed variable command: the run reaches
            # both calls and each is the recorded python3 shim, with no secret on it.
            assert run.returncode == 0, run.stderr
            py = [c for c in run.calls if c.name == "python3"]
            assert len(py) == 2 and all(
                c.argv[:2] == ["-m", "scripts.deploy.idp_export"] for c in py
            ), py
            assert py[1].argv[-2:] == ["--output", "/dev/null"]
        assert (
            bypass_shapes((SCRIPTS / name).read_text(), allow_variables=("PYTHON",))
            == []
        )

    def test_neuter_the_password_back_on_the_kcadm_argv_is_detected(
        self, tmp_path: Path, name: str
    ) -> None:
        text = (SCRIPTS / name).read_text()
        old = '  <<<"${KEYCLOAK_ADMIN_PASSWORD}" >/dev/null'
        assert old in text
        neutered = text.replace(
            old, '  --password "${KEYCLOAK_ADMIN_PASSWORD}" >/dev/null'
        )
        found = leaks(_run_kcadm_script(tmp_path, name, neutered), [KC_PW])
        assert any("kubectl argv" in f for f in found), found


def test_neuter_the_password_on_the_allow_listed_python_call_is_detected(
    tmp_path: Path,
) -> None:
    """r8 B1: the PYTHON allow-list is only safe if a secret on that argv goes red."""
    name = "export-idp-federation.sh"
    text = (SCRIPTS / name).read_text()
    old = '"${PYTHON}" -m "${IDP_EXPORT_MODULE}" \\\n    --identity-providers'
    assert text.count(old) == 2
    neutered = text.replace(
        old,
        '"${PYTHON}" -m "${IDP_EXPORT_MODULE}" --pw "${IDP_CLIENT_SECRET}" \\\n    --identity-providers',
        1,
    )
    # the admin password is unset before this point (so it cannot be planted here);
    # a secret still in the environment stands in for any secret on this argv
    found = leaks(_run_kcadm_script(tmp_path, name, neutered), [IDP_SECRET])
    assert any(f.startswith("python3 argv") for f in found), found


def test_both_scripts_use_the_same_pod_template_as_setup_vault() -> None:
    """One definition of the in-pod template across every script that reaches Vault."""
    for path in (SCRIPTS / "setup-vault.sh", SCOPES, VERIFY):
        assert POD_TEMPLATE_LINE in path.read_text(), path.name
    assert re.search(r"env \"VAULT_TOKEN=", VERIFY.read_text()) is None
