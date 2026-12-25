"""The Redis commands the memory-server REALLY sends stay inside its ACL grant (#513, F-RL-1).

The defect (measured live on rc2b, 2026-12-17): ``rate_limit.spend()`` called redis-py's
``incr(key)``, which puts ``INCRBY`` on the wire. The chart overlays grant the
``memory-server`` user ``-@all`` plus an explicit list that has ``+incr`` and no
``+incrby``, so Redis answered ``NoPermissionError`` and every live search failed closed.
The limiter's unit tests ran on an in-memory fake that accepts ``incr``: the one instrument
that cannot see the wire.

This guard records the command NAMES at the ``execute_command`` level of the REAL redis-py
client objects (the ones the production factories build; only the network is absent), for
every path of every memory-server Redis client, and asserts the set is a subset of the
grant PARSED from both overlays. Two blind spots of this seam:

1. The connection handshake (``AUTH``, ``HELLO``, ``SELECT``, ``CLIENT SETINFO``), which is
   sent below ``execute_command``; the overlays grant those explicitly and
   ``test_chart_redis_acl.py`` owns that line.
2. Pipelines and transactions: ``Pipeline.execute_command`` overrides the patched method, so
   queued commands never reach the recorder. There are none in src today;
   ``test_no_pipeline_or_transaction_call_sites_in_src`` fails if one appears, so it cannot
   slip in unguarded (a driver using the pipeline seam must then be added here).

Neuters (record in the build record): put ``incr()`` back in the limiter; drop a granted
command from the parsed grant; add a ``from_url`` client without a driver here.
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import redis
import redis.asyncio

import audittrace
from audittrace import identity
from audittrace.config import Settings
from audittrace.identity import UserContext
from audittrace.routes import health
from audittrace.services import async_persist, layer_cache
from audittrace.services.async_persist import (
    AsyncPersistConsumer,
    AsyncPersistProducer,
    serialise_record,
)
from audittrace.services.web_search import rate_limit
from audittrace.tools import cache as tool_cache

REPO = Path(__file__).resolve().parents[1]
OVERLAYS = (
    REPO / "charts/audittrace/values-redis-acl.yaml",
    REPO / "charts/audittrace/values-redis-acl-monitoring.yaml",
)
ACL_USER = "user memory-server "

Grant = frozenset[tuple[str, str | None]]


def parse_grant(overlay: Path) -> Grant:
    """The ``+cmd`` / ``+cmd|sub`` tokens of the ``user memory-server`` line.

    Only tokens that start with ``+`` or ``-`` are read (the password part never is kept or
    printed). Fail closed: exactly one such line, ``-@all`` before any grant, no ``+@``
    category.
    """
    lines = [
        ln for ln in overlay.read_text(encoding="utf-8").splitlines() if ACL_USER in ln
    ]
    assert len(lines) == 1, f"{overlay.name}: expected one memory-server user line"
    rules = [t for t in lines[0].split() if t[:1] in "+-"]
    assert rules[:1] == ["-@all"], f"{overlay.name}: the grant must start from -@all"
    grant: set[tuple[str, str | None]] = set()
    for token in rules[1:]:
        assert token.startswith("+") and not token.startswith("+@"), token
        name, _, sub = token[1:].lower().partition("|")
        grant.add((name, sub or None))
    return frozenset(grant)


def not_granted(wire: set[str], grant: Grant) -> list[str]:
    """The wire command names the grant does not cover (``XGROUP CREATE`` = xgroup|create)."""
    missing = []
    for command in sorted(wire):
        name, _, sub = command.lower().partition(" ")
        if (name, None) not in grant and (name, sub or None) not in grant:
            missing.append(command)
    return missing


GRANTS = [parse_grant(o) for o in OVERLAYS]


# ----------------------------------------------------------- the wire recorder
def _replies(incr_value: int = 1, ttl_value: int = 3600) -> dict[str, Any]:
    """Canned, already-parsed replies per command (the callbacks sit below this seam)."""
    entry = serialise_record(kwargs=_record_kwargs(), pending_tool_calls=None)
    return {
        "SET": True,
        "INCR": incr_value,
        "INCRBY": incr_value,
        "TTL": ttl_value,
        "EXPIRE": True,
        "GET": None,
        "SETEX": True,
        "DEL": 1,
        "SCAN": (0, ["audittrace:k"]),
        "XADD": "1-0",
        "XACK": 1,
        "XGROUP CREATE": True,
        "XLEN": 0,
        "XPENDING": lambda args: (
            {"pending": 0}
            if len(args) == 3
            else [
                {
                    "message_id": "1-0",
                    "consumer": "c",
                    "time_since_delivered": 1000,
                    "times_delivered": 1,
                }
            ]
        ),
        "XCLAIM": [("1-0", entry)],
        "XREADGROUP": [],
    }


def _record_kwargs() -> dict[str, Any]:
    return {
        "project": "P",
        "source": "chat",
        "question": "q",
        "answer": "a",
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "session_id": "s",
        "model": "m",
        "user_id": "u",
        "duration_ms": 1,
    }


class Wire:
    """Record ``args[0]`` of every ``execute_command`` on the real sync and async clients."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, replies: dict[str, Any]):
        self.names: set[str] = set()
        self._replies = replies

        def answer(args: tuple[Any, ...]) -> Any:
            name = str(args[0]).upper()
            self.names.add(name)
            reply = self._replies[name]
            return reply(args) if callable(reply) else reply

        def sync_execute(_self: Any, *args: Any, **_options: Any) -> Any:
            return answer(args)

        async def async_execute(_self: Any, *args: Any, **_options: Any) -> Any:
            return answer(args)

        monkeypatch.setattr(redis.Redis, "execute_command", sync_execute)
        monkeypatch.setattr(redis.asyncio.Redis, "execute_command", async_execute)


@pytest.fixture(autouse=True)
def _production_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ``from_url`` factories, fresh singletons, no network (the clients are lazy)."""
    settings = SimpleNamespace(
        redis_url="redis://localhost:6379/2",
        redis_password="not-a-real-password",
        redis_username="memory-server",
        token_cache_ttl_seconds=60,
        memory_tool_cache_ttl_seconds=60,
    )
    monkeypatch.setattr("audittrace.config.get_settings", lambda: settings)
    monkeypatch.setattr(identity, "_token_cache", None)
    monkeypatch.setattr(identity, "_redis_client", None)
    monkeypatch.setattr(layer_cache, "_layer_cache", None)
    monkeypatch.setattr(tool_cache, "_tool_result_cache", None)
    monkeypatch.setattr(async_persist, "_async_persist_redis", None)
    monkeypatch.setattr(async_persist, "_async_persist_producer", None)


# ------------------------------------------------------------------- the drivers
def _ctx() -> UserContext:
    return UserContext(
        user_id="u", username="u", agent_type="t", scopes=("s",), token_id=None
    )


def _drive_token_cache(_mp: pytest.MonkeyPatch) -> None:
    cache = identity.get_token_cache()
    cache.get("h")
    cache.put("h", _ctx(), ttl_seconds=30)
    cache.invalidate("h")
    cache.clear()
    cache.size()


def _drive_layer_cache(_mp: pytest.MonkeyPatch) -> None:
    store = layer_cache.get_layer_cache()
    store.get("k")
    store.set("k", [{"a": 1}], 30)
    store.invalidate("k")


def _drive_tool_cache(_mp: pytest.MonkeyPatch) -> None:
    cache = tool_cache.get_tool_result_cache()
    cache.get("id")
    cache.put("id", {"r": 1})
    cache.clear()
    cache.size()


def _persist_settings() -> Settings:
    return Settings(
        async_persist_enabled=True,
        async_persist_stream="audittrace:persist:stream",
        async_persist_dlq="audittrace:persist:dlq",
        async_persist_group="g",
    )


def _drive_persist_producer(_mp: pytest.MonkeyPatch) -> None:
    producer = AsyncPersistProducer(
        settings=_persist_settings(), redis=async_persist.get_async_persist_redis()
    )
    asyncio.run(producer.enqueue(kwargs=_record_kwargs(), pending_tool_calls=None))


def _drive_persist_consumer(_mp: pytest.MonkeyPatch) -> None:
    consumer = AsyncPersistConsumer(
        settings=_persist_settings(),
        persist_callable=AsyncMock(return_value=1),
        flush_tool_calls_callable=AsyncMock(return_value=None),
        redis=async_persist.get_async_persist_redis(),
        consumer_name="c",
    )

    async def cycle() -> None:
        await consumer.run_once()
        await consumer._move_to_dlq("1-0", {"f": "v"}, reason="r", attempt=1)

    asyncio.run(cycle())


def _drive_health_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the production ``_async_persist_health_fields`` (it swallows every exception, so
    the ``must_send`` / ``not_granted`` asserts below are what catch a drifted command)."""
    persist = _persist_settings()
    monkeypatch.setattr(health, "get_settings", lambda: persist)
    fields = asyncio.run(health._async_persist_health_fields())
    assert fields["async_persist_enabled"] == "true"


# client -> (driver, commands the driver must be seen to send: keeps the seam honest)
CLIENTS: dict[str, tuple[Callable[[pytest.MonkeyPatch], None], set[str]]] = {
    "identity.token_cache": (
        _drive_token_cache,
        {"GET", "SETEX", "DEL", "SCAN"},
    ),
    "services.layer_cache": (_drive_layer_cache, {"GET", "SETEX", "DEL"}),
    "tools.cache": (_drive_tool_cache, {"GET", "SETEX", "DEL", "SCAN"}),
    "async_persist.producer": (_drive_persist_producer, {"XADD"}),
    "async_persist.consumer": (
        _drive_persist_consumer,
        {"XGROUP CREATE", "XPENDING", "XCLAIM", "XREADGROUP", "XACK", "XADD"},
    ),
    "routes.health": (_drive_health_probe, {"XLEN", "XPENDING"}),
}


# ------------------------------------------------------------------------ tests
def test_the_parsed_grant_reads_both_overlays_and_is_the_same() -> None:
    assert len(GRANTS) == 2
    assert all(len(g) >= 15 for g in GRANTS), "the parser read nothing"
    assert GRANTS[0] == GRANTS[1]
    assert ("incr", None) in GRANTS[0]
    assert ("incrby", None) not in GRANTS[0]
    assert ("client", "setinfo") in GRANTS[0]


def test_the_subset_check_is_live_a_dropped_grant_turns_it_red() -> None:
    grant = GRANTS[0]
    assert not_granted({"INCR", "XGROUP CREATE"}, grant) == []
    assert not_granted({"INCR"}, grant - {("incr", None)}) == ["INCR"]
    assert not_granted({"INCRBY"}, grant) == ["INCRBY"]
    assert not_granted({"CLIENT KILL"}, grant) == ["CLIENT KILL"]


@pytest.mark.parametrize("grant", GRANTS, ids=[o.name for o in OVERLAYS])
@pytest.mark.parametrize(
    ("path", "replies", "expected"),
    [
        pytest.param(
            "first_spend", _replies(incr_value=1), {"SET", "INCR", "TTL"}, id="first"
        ),
        pytest.param(
            "counter_without_ttl",
            _replies(incr_value=1, ttl_value=-1),
            {"SET", "INCR", "TTL", "EXPIRE"},
            id="no-ttl",
        ),
        pytest.param(
            "over_limit", _replies(incr_value=99), {"SET", "INCR", "TTL"}, id="over"
        ),
    ],
)
def test_the_limiter_sends_only_granted_commands(
    monkeypatch: pytest.MonkeyPatch,
    grant: Grant,
    path: str,
    replies: dict[str, Any],
    expected: set[str],
) -> None:
    wire = Wire(monkeypatch, replies)
    monkeypatch.setattr(
        rate_limit, "build_redis", async_persist.get_async_persist_redis
    )
    try:
        asyncio.run(rate_limit.spend(f"user-{path}", 5))
    except (
        Exception
    ) as exc:  # the over-limit path raises its 429 after the wire is used
        assert getattr(exc, "status", None) == 429, exc
    assert not_granted(wire.names, grant) == [], (
        "the limiter sends a command the ACL denies"
    )
    assert wire.names == expected, wire.names


@pytest.mark.parametrize("grant", GRANTS, ids=[o.name for o in OVERLAYS])
@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_every_memory_server_client_sends_only_granted_commands(
    monkeypatch: pytest.MonkeyPatch, grant: Grant, client: str
) -> None:
    drive, must_send = CLIENTS[client]
    wire = Wire(monkeypatch, _replies())
    drive(monkeypatch)
    assert must_send <= wire.names, (
        f"{client}: the driver no longer reaches {must_send - wire.names}"
    )
    assert not_granted(wire.names, grant) == [], f"{client}: {sorted(wire.names)}"


def _attr_call_sites(attrs: frozenset[str]) -> list[str]:
    """``path:line`` of every ``x.<attr>(...)`` call in src, by stdlib ast."""
    src = Path(audittrace.__file__).parent
    found = []
    for path in sorted(src.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in attrs
            ):
                found.append(f"{path.relative_to(src).as_posix()}:{node.lineno}")
    return found


def test_the_call_site_scan_is_live_it_finds_a_planted_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "planted.py").write_text("def f(r):\n    return r.pipeline()\n")
    monkeypatch.setattr(audittrace, "__file__", str(tmp_path / "__init__.py"))
    assert _attr_call_sites(frozenset({"pipeline"})) == ["planted.py:2"]


def test_no_pipeline_or_transaction_call_sites_in_src() -> None:
    """Blind spot 2 of the seam: a pipeline would send commands the recorder never sees."""
    assert _attr_call_sites(frozenset({"pipeline", "transaction"})) == []


def test_every_redis_client_factory_in_src_has_a_driver_here() -> None:
    """A new ``from_url`` client must join this guard (a different instrument: stdlib ast)."""
    src = Path(audittrace.__file__).parent
    sites: dict[str, int] = {}
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        count = sum(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "from_url"
            for n in ast.walk(tree)
        )
        if count:
            sites[path.relative_to(src).as_posix()] = count
    assert sites == {
        "identity.py": 1,
        "services/layer_cache.py": 1,
        "tools/cache.py": 1,
        "services/async_persist.py": 1,
    }
    assert (
        len(CLIENTS) == 6
    )  # token, layer, tool, producer, consumer, health (shares the async client)
