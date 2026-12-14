"""F39 round 11 (A2): the Redis databases are swapped; the console lives in db 0.

Redis 7.2 cannot bind an ACL user to a database, so the console user cannot be
*kept* out of the memory server's keys by a key pattern alone if it may ``SELECT``
the memory server's database and ``SCAN`` it. The chart therefore puts the console in
db 0 (the database a connection starts in, so its clients send no ``SELECT``) and
denies ``SELECT`` to it (``-select`` on the console ACL line); the memory server moves
to a non-zero database from ``memoryServer.redis.db`` and keeps ``+select``.

Render-level guards, each with a neuter in the build record:

* console URI database is 0 and the memory-server URL database is not 0;
* the console ACL line ends its grants with ``-select`` in BOTH overlays and no
  token after it re-grants ``select`` (``+select``, ``+@all``, ``+@connection``, ...);
* the memory-server ACL line still allows ``select``;
* the template refuses equal databases and a non-zero console database.
Mocks: none (``helm template``).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_chart_redis_acl import (
    CONSOLE_ON,
    OVERLAY_A,
    OVERLAY_C,
    _docs,
    _env,
    _one,
    _refused,
)

ACL_ANNOTATION = "vault.hashicorp.com/agent-inject-template-users.acl"
OVERLAYS = pytest.mark.parametrize("overlay", [OVERLAY_A, OVERLAY_C], ids=["A", "C"])
#: Tokens that would hand ``select`` back to a user after a ``-select`` (A4: the
#: render guard rejects ANY token after ``-select`` that is not a ``-`` denial; this
#: list is only the set the guard's own self-test must reject).
_REGRANTS = (
    "allcommands",
    "+@all",
    "+@connection",
    "+@fast",
    "+select",
    "+client|tracking",
    "+@dangerous",
    "~*",
)


def regrants_after_select(tokens: list[str]) -> list[str]:
    """Tokens after the LAST ``-select`` that are not ``-`` command denials."""
    assert "-select" in tokens, tokens
    idx = len(tokens) - 1 - tokens[::-1].index("-select")
    return [t for t in tokens[idx + 1 :] if not t.startswith("-")]


def _acl_line(overlay: Path, user: str) -> list[str]:
    docs = _docs(CONSOLE_ON, (overlay,))
    sts = _one(docs, "StatefulSet", "audittrace-redis-master")
    tpl = sts["spec"]["template"]["metadata"]["annotations"][ACL_ANNOTATION]
    lines = [ln for ln in tpl.splitlines() if ln.startswith(f"user {user} ")]
    assert len(lines) == 1, f"user {user}: {len(lines)} lines"
    return lines[0].split()


def _console_uri_db(overlay: Path) -> int:
    docs = _docs(CONSOLE_ON, (overlay,))
    dep = _one(docs, "Deployment", "audittrace-librechat")
    tpl = dep["spec"]["template"]["metadata"]["annotations"][
        "vault.hashicorp.com/agent-inject-template-env"
    ]
    m = re.search(r"redis-master:6379/(\d+)'", tpl)
    assert m, tpl
    return int(m.group(1))


def _memory_server_db(overlay: Path, *extra: str) -> int:
    docs = _docs((*CONSOLE_ON, *extra), (overlay,))
    dep = _one(docs, "Deployment", "audittrace-memory-server")
    url = _env(dep, "memory-server")["AUDITTRACE_REDIS_URL"]["value"]
    m = re.fullmatch(r"redis://[^/]+/(\d+)", url)
    assert m, url
    return int(m.group(1))


@OVERLAYS
def test_console_db_is_zero_and_memory_server_db_is_not(overlay: Path) -> None:
    console = _console_uri_db(overlay)
    memory = _memory_server_db(overlay)
    assert console == 0
    assert memory != console


@OVERLAYS
def test_console_acl_denies_select_and_nothing_regrants_it(overlay: Path) -> None:
    tokens = _acl_line(overlay, "console")
    assert "-select" in tokens
    assert regrants_after_select(tokens) == []
    assert "+select" not in tokens


@pytest.mark.parametrize("regrant", _REGRANTS)
def test_the_regrant_guard_rejects_every_regrant_after_select(regrant: str) -> None:
    """Guard self-test (A4): a line with a re-grant after -select is flagged."""
    assert regrants_after_select(["-@all", "+@read", "-select", regrant]) == [regrant]
    assert regrants_after_select(["-select", "-move", regrant, "-copy"]) == [regrant]
    assert regrants_after_select(["-select", "-move", "-copy"]) == []


#: Round 12: cross-database channels the category grants still carry. Measured
#: unused by the fork and its Redis libraries (CODE-INDEX @ 9afd7c06f; ioredis 5.3.2,
#: @redis/client 5.10.0, @keyv/redis 5.1.6, rate-limit-redis).
_R12_DENIALS = (
    "-client|tracking",
    "-client|caching",
    "-move",
    "-copy",
    "-script|flush",
    "-function",
)


@OVERLAYS
@pytest.mark.parametrize("denial", _R12_DENIALS)
def test_console_acl_denies_the_cross_database_channels_after_select(
    overlay: Path, denial: str
) -> None:
    tokens = _acl_line(overlay, "console")
    idx = len(tokens) - 1 - tokens[::-1].index("-select")
    assert denial in tokens[idx + 1 :], (denial, tokens[idx:])


def test_both_overlays_carry_the_same_console_line() -> None:
    assert _acl_line(OVERLAY_A, "console") == _acl_line(OVERLAY_C, "console")


@OVERLAYS
def test_memory_server_acl_still_allows_select(overlay: Path) -> None:
    tokens = _acl_line(overlay, "memory-server")
    assert "+select" in tokens
    assert "-select" not in tokens


def test_memory_server_db_follows_the_chart_value() -> None:
    assert _memory_server_db(OVERLAY_A, "memoryServer.redis.db=5") == 5


def test_equal_databases_are_refused() -> None:
    _refused((*CONSOLE_ON, "memoryServer.redis.db=0"), (OVERLAY_A,), "must differ")


def test_equal_databases_are_refused_even_with_the_console_off() -> None:
    sets = tuple(s for s in CONSOLE_ON if "librechat.redis.enabled" not in s)
    _refused((*sets, "memoryServer.redis.db=0"), (OVERLAY_A,), "must differ")


def test_a_non_zero_console_db_is_refused() -> None:
    _refused((*CONSOLE_ON, "console.librechat.redis.db=1"), (OVERLAY_A,), "must be 0")
