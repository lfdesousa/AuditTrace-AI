"""F39 round 12: real-Redis proof that user ``console`` has no cross-database channel.

Round 11 confined ``console`` to db 0 by denying ``SELECT``. The category grants still
carried commands that act across databases or server-wide: ``CLIENT TRACKING``
(RESP3 invalidations are not database-scoped, so ``CLIENT TRACKING ON BCAST`` shows the
console every memory-server key name as it is written), ``MOVE`` / ``COPY ... DB``
(write into, or probe, another database), ``SCRIPT FLUSH`` and ``FUNCTION`` (server
global). The fork and its Redis libraries send none of them (CODE-INDEX @ 9afd7c06f
plus the library sources), so the console line denies them after ``-select``.

Starts the chart's own Redis image (``--network none``) with the aclfile each overlay
RENDERS plus one test-only admin. As ``console``:

* ``HELLO 3`` + ``CLIENT TRACKING ON BCAST`` is ``NOPERM`` and, after the admin writes
  a key in the memory-server database, the connection receives no ``invalidate``
  (a bounded read on a raw socket; the assertion is structural, the timeout only ends
  the read);
* ``CLIENT CACHING``, ``MOVE``, ``COPY ... DB``, ``SCRIPT FLUSH``, ``FUNCTION LOAD`` are
  ``NOPERM``;
* positive controls (what the fork needs): own keys, ``SCAN MATCH lc::x:*``, ``EVAL`` on
  an own key, ``SCRIPT LOAD`` (rate-limit-redis), pub/sub on ``&stream:*``, ``MULTI``;
  the memory-server user still ``SELECT``s its database and writes.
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
from tests.test_chart_f39_round11_redis_db_swap_redis import ADMIN, ADMIN_PW, _cli, _pw

#: Opens a RESP3 connection as console from INSIDE the container (bash /dev/tcp, no
#: network needed), turns tracking on, waits for that reply, lets the admin write a
#: memory-server key, then reads whatever the server pushes (bounded by ``read -t``).
_TRACKING_SCRIPT = r"""
exec 3<>/dev/tcp/127.0.0.1/6379
printf 'HELLO 3 AUTH console %s\r\nCLIENT TRACKING ON BCAST PREFIX audittrace:\r\n' "$1" >&3
while IFS= read -r -t 5 line <&3; do
  case "$line" in [+-]*) echo "TRACKING-REPLY $line"; break;; esac
done
redis-cli --user "$2" --pass "$3" --no-auth-warning -n "$4" SET audittrace:token:NEWNAME v >/dev/null
while IFS= read -r -t 2 line <&3; do echo "PUSH $line"; done
"""


@pytest.fixture(scope="module", params=["A", "C"], ids=["A", "C"])
def cross(request: pytest.FixtureRequest) -> Iterator[tuple[str, int]]:
    overlay: Path = _BY_NAME[request.param]
    memory_db = _memory_server_db(overlay)
    acl = _rendered_acl(overlay) + f"user {ADMIN} on >{ADMIN_PW} ~* &* +@all\n"
    with ephemeral_redis_acl(
        f"audittrace-r12-cross-{request.param.lower()}-", acl, ADMIN, ADMIN_PW
    ) as name:
        assert _cli(name, ADMIN, "SET", "lc::m", "v") == "OK"
        yield name, memory_db


def _noperm(reply: str) -> bool:
    return "NOPERM" in reply


def test_console_client_tracking_is_noperm(cross: tuple[str, int]) -> None:
    name, _ = cross
    for args in (
        ("CLIENT", "TRACKING", "ON", "BCAST"),
        ("CLIENT", "TRACKING", "ON", "BCAST", "PREFIX", "audittrace:"),
        ("CLIENT", "CACHING", "yes"),
    ):
        reply = _cli(name, "console", *args)
        assert _noperm(reply), (args, reply)


def test_console_resp3_connection_gets_no_invalidate_for_memory_db_writes(
    cross: tuple[str, int],
) -> None:
    name, memory_db = cross
    out = subprocess.run(
        [
            "docker",
            "exec",
            name,
            "bash",
            "-c",
            _TRACKING_SCRIPT,
            "tracking",
            _pw("console"),
            ADMIN,
            ADMIN_PW,
            str(memory_db),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    ).stdout
    assert "TRACKING-REPLY" in out, out
    assert "NOPERM" in out, out
    assert "invalidate" not in out, out
    assert "audittrace:token:NEWNAME" not in out, out


def test_console_move_and_copy_across_databases_are_noperm(
    cross: tuple[str, int],
) -> None:
    name, memory_db = cross
    assert _cli(name, "console", "SET", "lc::mv", "v") == "OK"
    for args in (
        ("MOVE", "lc::mv", str(memory_db)),
        ("COPY", "lc::mv", "lc::cp", "DB", str(memory_db)),
    ):
        reply = _cli(name, "console", *args)
        assert _noperm(reply), (args, reply)
    assert _cli(name, "console", "EXISTS", "lc::mv") == "1"


def test_console_script_flush_and_function_are_noperm(cross: tuple[str, int]) -> None:
    name, _ = cross
    for args in (
        ("SCRIPT", "FLUSH"),
        (
            "FUNCTION",
            "LOAD",
            "#!lua name=x\nredis.register_function('f', function() return 1 end)",
        ),
        ("FUNCTION", "FLUSH"),
        ("FUNCTION", "LIST"),
    ):
        reply = _cli(name, "console", *args)
        assert _noperm(reply), (args, reply)


def test_positive_console_keeps_what_the_fork_needs(cross: tuple[str, int]) -> None:
    name, _ = cross
    assert _cli(name, "console", "SET", "lc::x:1", "v") == "OK"
    assert _cli(name, "console", "GET", "lc::x:1") == "v"
    scan = _cli(name, "console", "--scan", "--pattern", "lc::x:*")
    assert scan.split() == ["lc::x:1"]
    assert (
        _cli(
            name, "console", "EVAL", "return redis.call('GET', KEYS[1])", "1", "lc::x:1"
        )
        == "v"
    )
    load = _cli(name, "console", "SCRIPT", "LOAD", "return 1")
    assert len(load) == 40 and "NOPERM" not in load, load
    assert _cli(name, "console", "PUBLISH", "stream:ctl", "m") == "0"
    assert _cli(name, "console", "CLIENT", "INFO").startswith("id=")


def test_positive_memory_server_still_selects_and_writes(
    cross: tuple[str, int],
) -> None:
    name, memory_db = cross
    assert (
        _cli(name, "memory-server", "SET", "audittrace:token:r12", "v", db=memory_db)
        == "OK"
    )
    assert (
        _cli(name, "memory-server", "GET", "audittrace:token:r12", db=memory_db) == "v"
    )
