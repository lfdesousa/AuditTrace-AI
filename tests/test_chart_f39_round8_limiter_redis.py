"""F39 round 8, D8: real-Redis replay of rate-limit-redis's commands as user ``console``.

The fork's ``limiterCache`` (``packages/api/src/cache/cacheFactory.ts:172-186``)
gives ``rate-limit-redis`` 4.2.0 a ``sendCommand`` that forwards every command to
``ioredisClient.call(...)``; the store then runs ``SCRIPT LOAD`` for two Lua
scripts, ``EVALSHA`` with ``KEYS[1] = <prefix>:<identifier>``, ``DECR`` and ``DEL``.
Laptop check 5c: ``EVALSHA`` on ``file_upload_ip_limiter:10.42.0.193`` was refused
with ``NOPERM`` for user ``console``.

This test starts the chart's own Redis image (the rendered ``image:``'s tag, the
same constant the other real-Redis tests use) with ``--network none``, a fake
password, and an ``--aclfile`` made of the user lines the chart RENDERS for each
overlay, then replays the exact calls as ``console``.

Provenance of the Lua (the one thing copied, not derived): ``rate-limit-redis``
4.2.0, ``dist/index.cjs`` ``scripts.increment`` / ``scripts.get`` after the
package's own ``.replaceAll(/^\\s+/gm, "").trim()``; resolved
``https://registry.npmjs.org/rate-limit-redis/-/rate-limit-redis-4.2.0.tgz`` (fork
``package-lock.json:36495-36497``). The SHA1 of each normalised script, computed
by the real package under node (``new RedisStore(...)`` then the SCRIPT LOAD
argument), is pinned below, so a drifted copy fails
``test_lua_copy_matches_the_package_sha1``.
Mocks: none.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._chart_cells import helm_template
from tests._redis_ephemeral import ephemeral_redis_acl
from tests.test_chart_f39_round5_console_acl import (
    ACL_ANNOTATION,
    CONSOLE_ON,
    FIXTURE,
    OVERLAY_A,
    OVERLAY_C,
)

# rate-limit-redis 4.2.0 dist/index.cjs scripts.increment, normalised.
INCREMENT_LUA = (
    'local totalHits = redis.call("INCR", KEYS[1])\n'
    'local timeToExpire = redis.call("PTTL", KEYS[1])\n'
    'if timeToExpire <= 0 or ARGV[1] == "1"\n'
    "then\n"
    'redis.call("PEXPIRE", KEYS[1], tonumber(ARGV[2]))\n'
    "timeToExpire = tonumber(ARGV[2])\n"
    "end\n"
    "return { totalHits, timeToExpire }"
)
# rate-limit-redis 4.2.0 dist/index.cjs scripts.get, normalised.
GET_LUA = (
    'local totalHits = redis.call("GET", KEYS[1])\n'
    'local timeToExpire = redis.call("PTTL", KEYS[1])\n'
    "return { totalHits, timeToExpire }"
)
#: SHA1 measured under node from the real package (SCRIPT LOAD argument).
INCREMENT_SHA1 = "3f424a504987d231baa2e19159bb5def8ad32f87"
GET_SHA1 = "6aeb97ed6086dcdeafdc6fda3999a0d0e38ec96a"

LIVE_DENIED = "file_upload_ip_limiter:10.42.0.193"
WINDOW_MS = "900000"
PASSWORDS = {"default": "fake-default-pw", "console": "fake-console-pw"}
_BY_NAME = {"A": OVERLAY_A, "C": OVERLAY_C}


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()  # noqa: S324 - Redis script id


def _families() -> list[str]:
    data = json.loads(FIXTURE.read_text())["limiter_keys"]["families"]
    return [f["prefix"] for f in data]


def _rendered_acl(overlay: Path) -> str:
    """The chart's rendered ACL user lines, Vault password placeholders made fake."""
    tpl = ""
    for doc in helm_template(CONSOLE_ON, files=(overlay,)):
        if doc["kind"] == "StatefulSet" and doc["metadata"]["name"].endswith(
            "redis-master"
        ):
            tpl = doc["spec"]["template"]["metadata"]["annotations"][ACL_ANNOTATION]
    lines = []
    for ln in tpl.splitlines():
        if not ln.startswith("user "):
            continue
        user = ln.split()[1]
        pw = PASSWORDS.get(user, f"fake-{user}-pw")
        lines.append(ln.replace(">{{ .Data.data.password }}", f">{pw}"))
    assert any(ln.startswith("user console ") for ln in lines)
    assert not any("{{" in ln for ln in lines)
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module", params=["A", "C"], ids=["A", "C"])
def redis_name(request: pytest.FixtureRequest) -> Iterator[str]:
    acl = _rendered_acl(_BY_NAME[request.param])
    with ephemeral_redis_acl(
        f"audittrace-r8-limiter-{request.param.lower()}-",
        acl,
        "default",
        PASSWORDS["default"],
    ) as name:
        yield name


def _cli(name: str, user: str, *args: str) -> str:
    out = subprocess.run(
        [
            "docker",
            "exec",
            name,
            "redis-cli",
            "--user",
            user,
            "--pass",
            PASSWORDS.get(user, f"fake-{user}-pw"),
            "--no-auth-warning",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return (out.stdout + out.stderr).strip()


def _script_load(name: str, user: str, lua: str) -> str:
    return _cli(name, user, "SCRIPT", "LOAD", lua)


def _limiter_cycle(name: str, key: str) -> list[str]:
    """What RedisStore does for one request: load, increment, get, decrement, reset."""
    inc = _script_load(name, "console", INCREMENT_LUA)
    get = _script_load(name, "console", GET_LUA)
    return [
        inc,
        get,
        _cli(name, "console", "EVALSHA", inc, "1", key, "0", WINDOW_MS),
        _cli(name, "console", "EVALSHA", get, "1", key),
        _cli(name, "console", "DECR", key),
        _cli(name, "console", "DEL", key),
    ]


def test_lua_copy_matches_the_package_sha1() -> None:
    assert _sha1(INCREMENT_LUA) == INCREMENT_SHA1
    assert _sha1(GET_LUA) == GET_SHA1


def test_helper_requires_a_rendered_console_line_with_no_template_left() -> None:
    acl = _rendered_acl(OVERLAY_A)
    assert "fake-console-pw" in acl and "{{" not in acl


def test_live_object_replays_through_every_rate_limit_redis_command(
    redis_name: str,
) -> None:
    out = _limiter_cycle(redis_name, LIVE_DENIED)
    assert out[0] == INCREMENT_SHA1 and out[1] == GET_SHA1
    assert "NOPERM" not in " ".join(out), out
    assert out[2].split()[0] == "1", out[2]  # first INCR
    assert out[4] == "(integer) 0" or out[4] == "0", out[4]  # DECR back to 0
    assert out[5] in ("1", "(integer) 1"), out[5]  # DEL removed the key


def test_every_limiter_family_replays_as_console(redis_name: str) -> None:
    families = _families()
    assert len(families) == 25
    inc = _script_load(redis_name, "console", INCREMENT_LUA)
    refused: list[str] = []
    for fam in families:
        for ident in ("10.42.0.193", "64f1c0ffee0000000000abcd"):
            key = f"{fam}:{ident}"
            reply = _cli(
                redis_name, "console", "EVALSHA", inc, "1", key, "0", WINDOW_MS
            )
            if "NOPERM" in reply or "ERR" in reply:
                refused.append(f"{key} -> {reply}")
            _cli(redis_name, "console", "DEL", key)
    assert refused == []


@pytest.mark.parametrize(
    "foreign",
    ["other:thing", "audittrace:x", "lc:x", "tools:write-fence:x", "x_limiter"],
)
def test_foreign_keys_stay_refused_for_console(redis_name: str, foreign: str) -> None:
    inc = _script_load(redis_name, "console", INCREMENT_LUA)
    reply = _cli(redis_name, "console", "EVALSHA", inc, "1", foreign, "0", WINDOW_MS)
    assert "NOPERM" in reply, reply
    assert "NOPERM" in _cli(redis_name, "console", "DEL", foreign)


def test_control_the_replay_itself_works_on_a_prefixed_key(redis_name: str) -> None:
    """Positive control: the same EVALSHA succeeds on an ``lc::`` key, so a NOPERM on
    a limiter key is about the key pattern and not about the script, the command or
    the harness."""
    assert _cli(redis_name, "console", "SET", "lc::control", "1") == "OK"
    assert _cli(redis_name, "console", "DEL", "lc::control") in ("1", "(integer) 1")
    inc = _script_load(redis_name, "console", INCREMENT_LUA)
    key = "lc::file_upload_ip_limiter:10.42.0.193"
    reply = _cli(redis_name, "console", "EVALSHA", inc, "1", key, "0", WINDOW_MS)
    assert reply.split()[0] == "1", reply
    _cli(redis_name, "console", "DEL", key)
