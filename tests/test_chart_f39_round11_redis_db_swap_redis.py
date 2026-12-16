"""F39 round 11 (A2): real-Redis proof that user ``console`` is confined to db 0.

Starts the chart's own Redis image (``--network none``) with an ``--aclfile`` made of
the user lines each overlay RENDERS plus one test-only admin user (as round 10). As
admin, memory-server-shaped keys are written in the memory-server database (the
rendered ``AUDITTRACE_REDIS_URL`` db). Then, as ``console``:

* ``SELECT <n>`` is ``NOPERM`` for every n in 1..15 (and ``ACL DRYRUN`` agrees for 0..15);
* ``SCAN`` in db 0 returns no ``audittrace:*`` name; ``SCAN MATCH lc::x:*`` works
  (the fork's cache ``clear()`` path);
* positive controls: ``GET``/``SET`` of ``lc::x`` in db 0 work; as ``memory-server``,
  ``SELECT <its db>`` then ``SET audittrace:token:x`` works.
Mocks: none.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._redis_ephemeral import ephemeral_redis_acl
from tests.test_chart_f39_round8_limiter_redis import _BY_NAME, _rendered_acl
from tests.test_chart_f39_round11_redis_db_swap import _memory_server_db

ADMIN = "swap-admin"
ADMIN_PW = "fake-swap-admin-pw"
MEMORY_KEYS = (
    "audittrace:token:0123abcd",
    "audittrace:layer-cache:episodic:private:u1:list",
    "audittrace:persist:stream",
)


def _pw(user: str) -> str:
    return ADMIN_PW if user == ADMIN else f"fake-{user}-pw"


def _cli(name: str, user: str, *args: str, db: int = 0) -> str:
    out = subprocess.run(
        [
            "docker",
            "exec",
            name,
            "redis-cli",
            "--user",
            user,
            "--pass",
            _pw(user),
            "--no-auth-warning",
            "-n",
            str(db),
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return (out.stdout + out.stderr).strip()


@pytest.fixture(scope="module", params=["A", "C"], ids=["A", "C"])
def swap(request: pytest.FixtureRequest) -> Iterator[tuple[str, int]]:
    overlay: Path = _BY_NAME[request.param]
    memory_db = _memory_server_db(overlay)
    acl = _rendered_acl(overlay) + f"user {ADMIN} on >{ADMIN_PW} ~* &* +@all\n"
    with ephemeral_redis_acl(
        f"audittrace-r11-swap-{request.param.lower()}-", acl, ADMIN, ADMIN_PW
    ) as name:
        for key in MEMORY_KEYS:
            assert _cli(name, ADMIN, "SET", key, "v", db=memory_db) == "OK"
        yield name, memory_db


def test_console_select_is_noperm_for_every_other_database(
    swap: tuple[str, int],
) -> None:
    name, _ = swap
    for n in range(1, 16):
        reply = _cli(name, "console", "SELECT", str(n))
        assert "NOPERM" in reply, (n, reply)


def test_acl_dryrun_denies_select_for_every_database(swap: tuple[str, int]) -> None:
    name, _ = swap
    allowed = []
    for n in range(0, 16):
        reply = _cli(name, ADMIN, "ACL", "DRYRUN", "console", "select", str(n))
        if "has no permissions to run the" not in reply:
            allowed.append((n, reply))
    assert allowed == []


def test_console_cannot_reach_the_memory_server_database(swap: tuple[str, int]) -> None:
    name, memory_db = swap
    assert memory_db != 0
    reply = _cli(name, "console", "SCAN", "0", "MATCH", "audittrace:*", db=memory_db)
    assert "NOPERM" in reply, reply


def test_console_scan_in_db0_sees_no_memory_server_name(swap: tuple[str, int]) -> None:
    name, _ = swap
    assert _cli(name, "console", "SET", "lc::own", "v") == "OK"
    out = _cli(name, "console", "--scan", "--pattern", "*")
    assert "audittrace:" not in out
    assert "lc::own" in out.split()


def test_console_scan_match_lc_namespace_works(swap: tuple[str, int]) -> None:
    name, _ = swap
    assert _cli(name, "console", "SET", "lc::x:1", "v") == "OK"
    out = _cli(name, "console", "--scan", "--pattern", "lc::x:*")
    assert out.split() == ["lc::x:1"]


def test_positive_console_get_set_in_db0(swap: tuple[str, int]) -> None:
    name, _ = swap
    assert _cli(name, "console", "SET", "lc::x", "val") == "OK"
    assert _cli(name, "console", "GET", "lc::x") == "val"


def test_positive_memory_server_selects_its_db_and_writes(
    swap: tuple[str, int],
) -> None:
    name, memory_db = swap
    assert (
        _cli(name, "memory-server", "SET", "audittrace:token:x", "v", db=memory_db)
        == "OK"
    )
    assert _cli(name, "memory-server", "GET", "audittrace:token:x", db=memory_db) == "v"
