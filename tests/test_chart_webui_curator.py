"""Chart guards for the hosted curator page (WEBUI-CURATOR-TOOL items 5(b) and 5(d)), as amended by ADDENDUM-2.

Destination: ``tests/test_chart_webui_curator.py``. Renders the chart with ``helm template``.
Supersedes the ADDENDUM-1 file of the same destination in ONE test, C9 (gate r1 S3 and S4): the whole
Content-Security-Policy is compared with the policy derived from the shipped page (``expected_csp``), so
``img-src 'self' data:`` (the ``data:`` tab icon), ``font-src 'none'`` and a hash-only ``style-src`` are pinned
with every other directive. The page has no ``style=`` attribute (webui console style landed first), so there
is no ``'unsafe-inline'`` branch any more. C1-C8 and C10-C16 are unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path

import pytest

from tests.test_chart_rendering import _docs, _find_workload, _render

REPO = Path(__file__).resolve().parents[1]
ORIGIN = "https://front.example.test"
ON = [
    "--set",
    "webui.enabled=true",
    "--set",
    f"webui.publicOrigin={ORIGIN}",
    "--set",
    f"keycloak.hostnameUrl={ORIGIN}",
    "--set",
    "console.enabled=true",
]
OFF = ["--set", "console.enabled=true"]
COLLECTIONS = ("decisions", "skills", "semantic", "ai_research_papers")
# IR-1: the image library is not a document collection but holds the same scope pair.
CORPUS_WRITE = {f"memory:corpus:{c}:write" for c in (*COLLECTIONS, "images")}
CORPUS_READ = {f"memory:corpus:{c}:read" for c in (*COLLECTIONS, "images")}
ADMIN_SCOPE, ADMIN_ROLE, CURATOR_ROLE = (
    "audittrace:admin",
    "audittrace-admin",
    "corpus-curator",
)
GATED = {
    ADMIN_SCOPE: [ADMIN_ROLE],
    **{scope: [CURATOR_ROLE] for scope in CORPUS_READ | CORPUS_WRITE},
}
GATEWAY_SA = "cluster.local/ns/istio-system/sa/istio-ingressgateway-service-account"


@pytest.fixture(scope="module")
def on() -> str:
    return _render(ON)


@pytest.fixture(scope="module")
def off() -> str:
    return _render(OFF)


def _names(rendered: str) -> set[tuple[str, str]]:
    return {(d["kind"], d["metadata"]["name"]) for d in _docs(rendered)}


def _realm(rendered: str) -> dict:
    return json.loads(
        _find_workload(rendered, "ConfigMap", "audittrace-keycloak-realm")["data"][
            "realm.json"
        ]
    )


def _corpus_write_holders(realm: dict) -> set[str]:
    return {
        c["clientId"]
        for c in realm["clients"]
        if CORPUS_WRITE
        & set(c.get("defaultClientScopes", []) + c.get("optionalClientScopes", []))
    }


def test_off_by_default_adds_no_object(on: str, off: str) -> None:
    """Equality pin: what `webui.enabled=true` adds is exactly this set, and the default adds none of it."""
    added = _names(on) - _names(off)
    assert added == {
        ("Deployment", "audittrace-webui"),
        ("Service", "audittrace-webui"),
        ("ServiceAccount", "audittrace-webui"),
        ("ConfigMap", "audittrace-webui-page"),
        ("ConfigMap", "audittrace-webui-nginx"),
        ("AuthorizationPolicy", "audittrace-allow-webui"),
    }
    assert _names(_render([])) & added == set()


def test_pod_is_digest_pinned_and_unprivileged(on: str) -> None:
    pod = _find_workload(on, "Deployment", "audittrace-webui")["spec"]["template"][
        "spec"
    ]
    (container,) = pod["containers"]
    assert re.fullmatch(
        r"[a-z0-9./-]+nginx-unprivileged@sha256:[0-9a-f]{64}", container["image"]
    )
    ctx = container["securityContext"]
    assert ctx["runAsNonRoot"] is True and ctx["readOnlyRootFilesystem"] is True
    assert ctx["allowPrivilegeEscalation"] is False and ctx["capabilities"]["drop"] == [
        "ALL"
    ]
    assert pod["automountServiceAccountToken"] is False
    assert "env" not in container and "envFrom" not in container


def test_page_is_the_repo_page_byte_for_byte(on: str) -> None:
    page = _find_workload(on, "ConfigMap", "audittrace-webui-page")["data"][
        "index.html"
    ]
    assert page.encode() == (REPO / "webui" / "index.html").read_bytes()


# One case-insensitive pattern for every script block, whatever its attributes.
_SCRIPT_BLOCK = re.compile(
    r"<script\b[^>]*>(.*?)</script[^>]*>", re.DOTALL | re.IGNORECASE
)


def _source_hash(text: str) -> str:
    return (
        "'sha256-"
        + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
        + "'"
    )


def expected_csp(page: str) -> dict[str, list[str]]:
    """The policy of base R5 for THIS page: one inline script, one style block, nothing else inline."""
    (script,) = _SCRIPT_BLOCK.findall(page)
    (style,) = re.findall(r"<style>(.*?)</style>", page, re.S)
    return {
        "default-src": ["'none'"],
        "script-src": [_source_hash(script)],
        "style-src": [_source_hash(style)],
        "connect-src": ["'self'"],
        "img-src": ["'self'", "data:"],
        "font-src": ["'none'"],
        "base-uri": ["'none'"],
        "form-action": ["'none'"],
        "frame-ancestors": ["'none'"],
    }


def served_csp(conf: str) -> dict[str, list[str]]:
    """The one Content-Security-Policy header of the nginx config, directive by directive."""
    (header,) = re.findall(
        r'add_header Content-Security-Policy "([^"]+)" always;', conf
    )
    directives = [d.split() for d in header.split(";") if d.strip()]
    assert len({d[0] for d in directives}) == len(directives), "a directive is repeated"
    return {d[0]: d[1:] for d in directives}


def test_security_headers_and_script_hash(on: str) -> None:
    """C9. Equality on the whole policy: a dropped ``data:``, a widened ``font-src`` or ``style-src``, an extra
    or a missing directive, or a hash that is not the shipped script's or style block's, all redden it."""
    conf = _find_workload(on, "ConfigMap", "audittrace-webui-nginx")["data"][
        "default.conf"
    ]
    page = (REPO / "webui" / "index.html").read_text(encoding="utf-8")
    assert re.findall(r"\bstyle\s*=\s*[\"'`]", page) == [], (
        "a style attribute needs 'unsafe-inline': not allowed"
    )
    assert served_csp(conf) == expected_csp(page)
    for header in (
        'X-Content-Type-Options "nosniff"',
        'X-Frame-Options "DENY"',
        'Referrer-Policy "no-referrer"',
        'Cache-Control "no-store"',
    ):
        assert f"add_header {header} always;" in conf


def test_route_sits_before_the_catch_all(on: str, off: str) -> None:
    http = _find_workload(on, "VirtualService", "audittrace-memory")["spec"]["http"]
    prefixes = [r.get("match", [{}])[0].get("uri", {}).get("prefix") for r in http]
    assert "/curator/" in prefixes, prefixes
    index = prefixes.index("/curator/")
    assert http[index]["route"][0]["destination"]["host"].startswith(
        "audittrace-webui."
    )
    assert "match" not in http[-1] and index < len(http) - 1
    off_http = _find_workload(off, "VirtualService", "audittrace-memory")["spec"][
        "http"
    ]
    assert all(
        r.get("match", [{}])[0].get("uri", {}).get("prefix") != "/curator/"
        for r in off_http
    )


def test_only_the_gateway_reaches_the_pod(on: str) -> None:
    spec = _find_workload(on, "AuthorizationPolicy", "audittrace-allow-webui")["spec"]
    assert spec["action"] == "ALLOW"
    assert [r["from"][0]["source"]["principals"] for r in spec["rules"]] == [
        [GATEWAY_SA]
    ]
    # The port restriction: the gateway may reach only the pod's one listening port.
    # Neuter: drop ``to.operation.ports`` from the policy template -> RED.
    assert [r["to"] for r in spec["rules"]] == [[{"operation": {"ports": ["8080"]}}]]


def _client(realm: dict, client_id: str) -> dict | None:
    return next((c for c in realm["clients"] if c["clientId"] == client_id), None)


def test_curator_client_shape(on: str, off: str) -> None:
    """One exact https redirect URI, PKCE, no admin scope, no chat scope; absent when the page is off."""
    assert _client(_realm(off), "audittrace-curator") is None
    client = _client(_realm(on), "audittrace-curator")
    assert client is not None, "audittrace-curator is not in the rendered realm"
    assert client["redirectUris"] == [f"{ORIGIN}/curator/"]
    assert client["webOrigins"] == [ORIGIN]
    assert client["attributes"]["post.logout.redirect.uris"] == f"{ORIGIN}/curator/"
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert client["publicClient"] is True and client["standardFlowEnabled"] is True
    assert (
        client["directAccessGrantsEnabled"] is False
        and client.get("serviceAccountsEnabled", False) is False
    )
    reads = {f"memory:{layer}:read" for layer in ("episodic", "procedural", "semantic")}
    writes = {
        f"memory:{layer}:write" for layer in ("episodic", "procedural", "semantic")
    }
    assert set(client["defaultClientScopes"]) == reads | CORPUS_READ
    assert set(client["optionalClientScopes"]) == writes | CORPUS_WRITE


def test_webui_client_has_no_dead_https_redirect(on: str, off: str) -> None:
    """OIDC-REDIRECT-URI-DRIFT: no https URI stays registered where no page is served."""
    for rendered in (on, off):
        client = _client(_realm(rendered), "audittrace-webui")
        assert [u for u in client["redirectUris"] if u.startswith("https://")] == []
        assert not any("*" in u for u in client["redirectUris"])


def test_compose_realm_webui_client_has_no_dead_https_redirect() -> None:
    """R6 in the plain Compose realm too: the file is imported as is on a fresh Compose
    install. Neuter: re-add ``https://audittrace.local/oauth2/callback`` to
    ``audittrace-webui`` in ``keycloak/realm-audittrace.json`` -> RED."""
    realm = json.loads((REPO / "keycloak" / "realm-audittrace.json").read_text())
    client = _client(realm, "audittrace-webui")
    assert [u for u in client["redirectUris"] if u.startswith("https://")] == []
    assert not any("*" in u for u in client["redirectUris"])


def test_corpus_write_holders_are_exactly_these_clients(on: str, off: str) -> None:
    """Equality pin: never the console clients, never audittrace-restricted, never audittrace-webui.
    audittrace-opencode holds ONE corpus write, the role-gated image one (ruling 2026-12-29)."""
    device = "audittrace-opencode"
    assert _corpus_write_holders(_realm(on)) == {
        "admin-client",
        "audittrace-curator",
        device,
    }
    assert _corpus_write_holders(_realm(off)) == {"admin-client", device}
    for rendered in (on, off):
        client = _client(_realm(rendered), device)
        held = set(client["defaultClientScopes"] + client["optionalClientScopes"])
        assert held & CORPUS_WRITE == {"memory:corpus:images:write"}


def test_hook_gates_the_scopes_by_role(on: str) -> None:
    """Text check only (the live leg proves the effect): the hook maps the role onto each corpus scope,
    keeps the admin-client service account working, and reconciles the curator client's redirect URI."""
    script = "\n".join(
        _find_workload(on, "ConfigMap", "audittrace-memory-scopes-script")[
            "data"
        ].values()
    )
    assert "corpus-curator" in script and "scope-mappings/realm" in script
    assert "service-account-user" in script
    assert "audittrace-curator" in script and f"{ORIGIN}/curator/" in script


# ---- ADDENDUM-1 -------------------------------------------------------------------------------------------


def _scopes(client: dict) -> set[str]:
    return set(
        client.get("defaultClientScopes", []) + client.get("optionalClientScopes", [])
    )


def test_admin_scope_holders_are_exactly_these_clients(on: str, off: str) -> None:
    """C11, equality pin: the curator client never holds it; no new holder appears."""
    for rendered in (on, off):
        holders = {
            c["clientId"]: "default"
            if ADMIN_SCOPE in c.get("defaultClientScopes", [])
            else "optional"
            for c in _realm(rendered)["clients"]
            if ADMIN_SCOPE in _scopes(c)
        }
        assert holders == {
            "admin-client": "default",
            "audittrace-opencode": "optional",
            "audittrace-webui": "optional",
        }


def test_realm_file_gates_scopes_by_role(on: str, off: str) -> None:
    """C12, equality pin on the whole scope-mapping map: a fresh install is gated from the first login, and the
    top-level realm file says the same."""
    top = json.loads(
        (REPO / "keycloak" / "realm-audittrace.json").read_text(encoding="utf-8")
    )
    for rendered in (on, off):
        realm = _realm(rendered)
        assert {r["name"] for r in realm.get("roles", {}).get("realm", [])} == {
            ADMIN_ROLE,
            CURATOR_ROLE,
        }
        entries = realm.get("scopeMappings", [])
        assert {e.get("clientScope"): sorted(e["roles"]) for e in entries} == GATED
        assert len(entries) == len(GATED)
        assert (
            top.get("roles") == realm["roles"]
            and top.get("scopeMappings") == realm["scopeMappings"]
        )


def test_service_accounts_that_hold_a_gated_scope_carry_the_role(
    on: str, off: str
) -> None:
    """C13: a role mapping takes the scope away from a service account that lacks the role (measured, A4).
    No human user in the realm file carries either role."""
    for rendered in (on, off):
        realm = _realm(rendered)
        users = {u["username"]: u for u in realm.get("users", [])}
        checked = set()
        for client in realm["clients"]:
            need = {
                role for scope, (role,) in GATED.items() if scope in _scopes(client)
            }
            if not (need and client.get("serviceAccountsEnabled")):
                continue
            user = users.get(f"service-account-{client['clientId']}")
            assert user is not None, (
                f"no service-account user for {client['clientId']} in the realm file"
            )
            assert user.get("serviceAccountClientId") == client["clientId"]
            assert need <= set(user.get("realmRoles", [])), (client["clientId"], need)
            checked.add(client["clientId"])
        assert checked == {"admin-client"}
        humans = [
            u for u in realm.get("users", []) if "serviceAccountClientId" not in u
        ]
        assert all(
            not ({ADMIN_ROLE, CURATOR_ROLE} & set(u.get("realmRoles", [])))
            for u in humans
        )


def test_hook_gates_the_admin_scope_by_role(on: str) -> None:
    """C14, text check only (legs A3/A4 on a throwaway and live L9-L12 prove the effect)."""
    script = "\n".join(
        _find_workload(on, "ConfigMap", "audittrace-memory-scopes-script")[
            "data"
        ].values()
    )
    local = (REPO / "scripts" / "setup-memory-scopes.sh").read_text(encoding="utf-8")
    for text in (script, local):
        assert (
            ADMIN_ROLE in text
            and "scope-mappings/realm" in text
            and "add-roles" in text
        )


def test_no_token_lifetime_override_is_added(on: str, off: str) -> None:
    """C15 (Q5), equality pin: the realm default and the set of client-level overrides stay what they are."""
    for rendered in (on, off):
        realm = _realm(rendered)
        assert realm["accessTokenLifespan"] == 86400
        overrides = {
            c["clientId"]: c["attributes"]["access.token.lifespan"]
            for c in realm["clients"]
            if "access.token.lifespan" in c.get("attributes", {})
        }
        assert overrides == {
            "audittrace-librechat": "300",
            "audittrace-acl-e2e": "900",
            "audittrace-session-e2e": "900",
        }


def test_pod_logs_to_the_streams_only(on: str) -> None:
    """C16: errors reach the logging system through stdout/stderr; nothing is written to a file."""
    conf = "\n".join(
        _find_workload(on, "ConfigMap", "audittrace-webui-nginx")["data"].values()
    )
    targets = set(re.findall(r"^\s*(?:access_log|error_log)\s+([^\s;]+)", conf, re.M))
    assert "/dev/stderr" in targets and targets <= {"/dev/stdout", "/dev/stderr", "off"}
    pod = _find_workload(on, "Deployment", "audittrace-webui")["spec"]["template"][
        "spec"
    ]
    assert all(
        set(volume) - {"name"} <= {"configMap", "emptyDir"}
        for volume in pod.get("volumes", [])
    )
