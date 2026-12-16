"""F39: Redis ACL users + console sessions on the shared Redis (chart renders).

Three ACL users on the one Redis, passwords from Vault (never in values, a
ConfigMap or a rendered manifest): ``default`` (monitoring only after step C),
``memory-server`` (``~audittrace:*``) and ``console`` (``~lc::*``). Two overlays
carry the Redis-side config because the bitnami subchart has no ACL values:
``values-redis-acl.yaml`` (steps A/B: ``default`` still full) and
``values-redis-acl-monitoring.yaml`` (step C: ``default`` monitoring only).

Falsifiability: each guard was neutered once in the chart source (11 mutations,
every one turns exactly the named test red); the results are in the build record.
Mocks: none. ``helm template`` is the system under test (helm must be on PATH).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, CELLS, CHART_DIR, helm_run

_SURFACE = Path(__file__).parent / "fixtures" / "f39_console_redis_surface.json"


def _limiter_families() -> list[str]:
    data = json.loads(_SURFACE.read_text())["limiter_keys"]["families"]
    return [f["prefix"] for f in data]


OVERLAY_A = CHART_DIR / "values-redis-acl.yaml"
OVERLAY_C = CHART_DIR / "values-redis-acl-monitoring.yaml"
CONSOLE = (*BASE_SET, *CELLS["c4-vault-console"])
CONSOLE_ON = (
    *CONSOLE,
    "console.librechat.redis.enabled=true",
    "memoryServer.redis.username=memory-server",
)
ACL_ANNOTATION = "vault.hashicorp.com/agent-inject-template-users.acl"


def _docs(sets: tuple[str, ...], files: tuple[Path, ...] = ()) -> list[dict[str, Any]]:
    proc = helm_run(sets, files=files)
    assert proc.returncode == 0, proc.stderr[-800:]
    return [d for d in yaml.safe_load_all(proc.stdout) if d]


def _one(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    hits = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(hits) == 1, f"{kind}/{name}: {len(hits)}"
    return hits[0]


def _env(deploy: dict[str, Any], container: str) -> dict[str, Any]:
    spec = deploy["spec"]["template"]["spec"]
    c = next(c for c in spec["containers"] if c["name"] == container)
    return {e["name"]: e for e in c.get("env", [])}


def _principals(docs: list[dict[str, Any]]) -> list[str]:
    pol = _one(docs, "AuthorizationPolicy", "audittrace-allow-redis")
    return [
        p
        for r in pol["spec"]["rules"]
        for f in r["from"]
        for p in f["source"]["principals"]
    ]


def _acl_users(docs: list[dict[str, Any]]) -> dict[str, str]:
    sts = _one(docs, "StatefulSet", "audittrace-redis-master")
    tpl = sts["spec"]["template"]["metadata"]["annotations"][ACL_ANNOTATION]
    users: dict[str, str] = {}
    for line in tpl.splitlines():
        if line.startswith("user "):
            _, name, rest = line.split(" ", 2)
            users[name] = rest
    return users


def _keys(rule: str) -> list[str]:
    return [t for t in rule.split() if t[0] in "~%"]


def _cmds(rule: str) -> list[str]:
    return [t for t in rule.split() if t[0] in "+-"]


# ---- off: the default render is unchanged ---------------------------------


def test_off_renders_no_redis_acl_and_no_console_redis_env() -> None:
    docs = _docs(CONSOLE)
    env = _env(_one(docs, "Deployment", "audittrace-librechat"), "librechat")
    assert "USE_REDIS" not in env and "REDIS_URI" not in env
    assert _principals(docs) == ["cluster.local/ns/audittrace/sa/memory-server"]
    sts = _one(docs, "StatefulSet", "audittrace-redis-master")
    assert ACL_ANNOTATION not in sts["spec"]["template"]["metadata"]["annotations"]
    ms_env = _env(_one(docs, "Deployment", "audittrace-memory-server"), "memory-server")
    assert "AUDITTRACE_REDIS_USERNAME" not in ms_env
    cm = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and "audittrace-server.hcl" in (d.get("data") or {})
    )
    assert not any(
        k in cm["data"]
        for k in (
            "role-redis.env",
            "role-librechat.env",
            "redis-server.hcl",
            "librechat.hcl",
        )
    )


# ---- on: env, URI, DB, principals, Vault ----------------------------------


def test_on_console_env_uri_db_prefix_and_vault_sourcing() -> None:
    docs = _docs(CONSOLE_ON, (OVERLAY_A,))
    dep = _one(docs, "Deployment", "audittrace-librechat")
    env = _env(dep, "librechat")
    assert env["USE_REDIS"]["value"] == "true"
    assert env["REDIS_KEY_PREFIX"]["value"] == "lc"
    assert "REDIS_URI" not in env, "the URI carries the password: Vault only"
    ann = dep["spec"]["template"]["metadata"]["annotations"]
    assert ann["vault.hashicorp.com/role"] == "librechat"
    tpl = ann["vault.hashicorp.com/agent-inject-template-env"]
    assert "kv/data/audittrace/redis/console" in tpl
    assert "redis://console:" in tpl and "audittrace-redis-master:6379/0'" in tpl
    c = next(
        c
        for c in dep["spec"]["template"]["spec"]["containers"]
        if c["name"] == "librechat"
    )
    script = "\n".join(c["args"])
    assert ". /vault/secrets/env" in script and "exec npm run backend" in script


def test_on_authorizationpolicy_has_memory_server_and_console_only() -> None:
    got = _principals(_docs(CONSOLE_ON, (OVERLAY_A,)))
    assert got == [
        "cluster.local/ns/audittrace/sa/memory-server",
        "cluster.local/ns/audittrace/sa/audittrace-librechat",
    ]


def test_on_memory_server_username_and_vault_path() -> None:
    docs = _docs(CONSOLE_ON, (OVERLAY_A,))
    dep = _one(docs, "Deployment", "audittrace-memory-server")
    assert (
        _env(dep, "memory-server")["AUDITTRACE_REDIS_USERNAME"]["value"]
        == "memory-server"
    )
    tpl = dep["spec"]["template"]["metadata"]["annotations"][
        "vault.hashicorp.com/agent-inject-template-env"
    ]
    assert 'secret "kv/data/audittrace/redis/memory-server"' in tpl
    assert 'secret "kv/data/audittrace/redis/main"' not in tpl


def test_on_vault_policies_and_roles() -> None:
    docs = _docs(CONSOLE_ON, (OVERLAY_A,))
    cm = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and "audittrace-server.hcl" in (d.get("data") or {})
    )
    data = cm["data"]
    assert "redis/*" in data["redis-server.hcl"]
    assert (
        "redis/console" in data["librechat.hcl"]
        and "redis/*" not in data["librechat.hcl"]
    )
    assert (
        "bound_service_account_names=audittrace-redis-master" in data["role-redis.env"]
    )
    assert "policies=redis-server" in data["role-redis.env"]
    assert (
        "bound_service_account_names=audittrace-librechat" in data["role-librechat.env"]
    )
    assert "policies=librechat" in data["role-librechat.env"]


def test_overlay_wires_aclfile_prepopulated_and_keeps_exporter_exclusion() -> None:
    docs = _docs(CONSOLE_ON, (OVERLAY_A,))
    ann = _one(docs, "StatefulSet", "audittrace-redis-master")["spec"]["template"][
        "metadata"
    ]["annotations"]
    assert ann["traffic.sidecar.istio.io/excludeInboundPorts"] == "9121"
    assert ann["vault.hashicorp.com/role"] == "redis"
    assert ann["vault.hashicorp.com/agent-init-first"] == "true"
    assert ann["vault.hashicorp.com/agent-pre-populate-only"] == "true"
    conf = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and "redis.conf" in (d.get("data") or {})
    )["data"]["redis.conf"]
    assert "aclfile /vault/secrets/users.acl" in conf
    assert "appendonly yes" in conf and 'save ""' in conf


# ---- the ACL itself --------------------------------------------------------


@pytest.mark.parametrize("overlay", [OVERLAY_A, OVERLAY_C])
def test_acl_users_are_isolated_by_key_pattern(overlay: Path) -> None:
    users = _acl_users(_docs(CONSOLE_ON, (overlay,)))
    assert set(users) == {"default", "memory-server", "console"}
    assert _keys(users["memory-server"]) == ["~audittrace:*"]
    # the prefix, the two raw fence families (round 6, node-redis has no keyPrefix) and
    # one anchored pattern per rate-limiter family (rounds 8 and 10, limiterCache goes
    # through ioredis call(); a leading-star glob would reach audittrace:* keys)
    assert _keys(users["console"]) == [
        "~lc::*",
        "~tools:global:write-fence:*",
        "~tools:mcp:write-fence:*",
        *(f"~{fam}:*" for fam in _limiter_families()),
    ]
    for name in ("memory-server", "console"):
        assert "+@all" not in _cmds(users[name])
        assert "-@dangerous" in _cmds(users[name]) or name == "memory-server"
        assert not {"+flushall", "+flushdb", "+keys", "+config", "+acl"} & set(
            _cmds(users[name])
        )
    assert "&stream:*" in users["console"].split()
    assert (
        "&*" not in users["console"].split() and "allchannels" not in users["console"]
    )


def test_acl_passwords_are_vault_references_never_literals() -> None:
    users = _acl_users(_docs(CONSOLE_ON, (OVERLAY_A,)))
    for name, rule in users.items():
        pw = [t for t in rule.split() if t.startswith(">")]
        assert len(pw) == 1, name
        assert pw[0].startswith(">{{") and "{{ .Data.data.password }}" in rule, name


def test_step_a_default_is_still_full_and_step_c_is_monitoring_only() -> None:
    a = _acl_users(_docs(CONSOLE_ON, (OVERLAY_A,)))["default"]
    c = _acl_users(_docs(CONSOLE_ON, (OVERLAY_C,)))["default"]
    assert "+@all" in a.split() and "~*" in a.split()
    assert "+@all" not in c.split() and "~*" not in c.split()
    assert "-@all" in c.split() and _keys(c) == ["%R~*"]
    for cmd in (
        "+ping",
        "+info",
        "+config|get",
        "+client|list",
        "+slowlog",
        "+scan",
        "+hello",
        "+select",
    ):
        assert cmd in c.split(), cmd
    writes = {
        "+set",
        "+del",
        "+eval",
        "+flushall",
        "+xadd",
        "+@write",
        "+@scripting",
        "+acl",
    }
    assert not writes & set(c.split())


def test_overlays_differ_only_in_the_default_user_line() -> None:
    def lines(path: Path) -> list[str]:
        tpl = yaml.safe_load(path.read_text())["redis"]["master"]["podAnnotations"][
            ACL_ANNOTATION
        ]
        return [ln for ln in tpl.splitlines() if not ln.startswith("user default ")]

    assert lines(OVERLAY_A) == lines(OVERLAY_C)
    a, c = (yaml.safe_load(p.read_text()) for p in (OVERLAY_A, OVERLAY_C))
    a["redis"]["master"]["podAnnotations"].pop(ACL_ANNOTATION)
    c["redis"]["master"]["podAnnotations"].pop(ACL_ANNOTATION)
    assert a == c


def test_key_prefix_default_matches_the_acl_pattern() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    prefix = values["console"]["librechat"]["redis"]["keyPrefix"]
    users = _acl_users(_docs(CONSOLE_ON, (OVERLAY_A,)))
    assert _keys(users["console"])[0] == f"~{prefix}::*"


# ---- refusals (fail closed at template time) -------------------------------


def _refused(sets: tuple[str, ...], files: tuple[Path, ...], needle: str) -> None:
    proc = helm_run(sets, files=files)
    assert proc.returncode != 0
    assert needle in proc.stderr, proc.stderr[-400:]


def test_console_db_other_than_zero_is_refused() -> None:
    # A2 (round 11) inverted the round-1 guard: the console is db 0, never 1+.
    _refused((*CONSOLE_ON, "console.librechat.redis.db=1"), (OVERLAY_A,), "must be 0")


def test_console_redis_requires_the_acl_overlay() -> None:
    _refused((*CONSOLE, "console.librechat.redis.enabled=true"), (), "redisAcl.enabled")


def test_console_redis_requires_vault() -> None:
    sets = (
        *BASE_SET,
        "vault.enabled=false",
        "console.enabled=true",
        "console.librechat.redis.enabled=true",
    )
    _refused(sets, (OVERLAY_A,), "vault.enabled")


def test_memory_server_username_requires_the_acl_overlay() -> None:
    _refused(
        (*CONSOLE, "memoryServer.redis.username=memory-server"), (), "redisAcl.enabled"
    )


def test_default_username_is_refused_for_the_memory_server() -> None:
    _refused((*CONSOLE, "memoryServer.redis.username=default"), (OVERLAY_A,), "default")


# ---- coupling with F38a: SCHEDULES_SINGLE_PROCESS only without Redis --------


def test_schedules_single_process_not_rendered_when_console_uses_redis() -> None:
    docs = _docs(CONSOLE_ON, (OVERLAY_A,))
    env = _env(_one(docs, "Deployment", "audittrace-librechat"), "librechat")
    assert env["USE_REDIS"]["value"] == "true"
    assert "SCHEDULES_SINGLE_PROCESS" not in env


def test_schedules_single_process_still_rendered_for_one_replica_without_redis() -> (
    None
):
    env = _env(_one(_docs(CONSOLE), "Deployment", "audittrace-librechat"), "librechat")
    assert env["SCHEDULES_SINGLE_PROCESS"]["value"] == "true"
