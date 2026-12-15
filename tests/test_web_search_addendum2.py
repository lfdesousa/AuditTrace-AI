"""B6 WEB-SEARCH-AUDITED ADDENDUM-2 -- C2 (the shared reader's contract: points 1, 2, 3, 5
and one refresh at a time), C5 (the application half of the derived probes) and C6 (ONE
module list and ONE engine for every AST guard). RED at base, except ``test_control_*``,
which are the measured neuters of the AST engine on stand-in sources.

The reader tests use ``Cache`` of ``tests/test_web_search_policy.py`` (a fake object, a
fake clock, a schema that is not the web-search one): no test waits on a wall clock.
"""

from __future__ import annotations

import ast
import asyncio
import bisect
import dataclasses
import importlib
import inspect
import ipaddress
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from tests._evidence_rig import all_rows
from tests._web_search_egress import (
    HAND_PUBLIC,
    HAND_REFUSED,
    REFUSED_IPV4_NETWORKS,
    derived_probes,
    sweep_probes,
)
from tests._web_search_modules import (
    CLEAN,
    PACKAGES,
    ROOT,
    SINGLE_FILES,
    STAND_INS,
    new_modules,
    violations,
)
from tests._web_search_rig import post_search, world
from tests.test_web_search_policy import GOOD, Cache, Clock

KEY = "policy/test/colour.json"
SNAPSHOT_FIELDS = ("outcome", "value", "sha256", "etag", "served_from_cache")
CONSTANT_ONLY = ("192.0.0.9", "192.0.0.10")


def build_reader(**bounds: Any) -> Any:
    reader = importlib.import_module("audittrace.services.runtime_config.reader")
    schema = importlib.import_module("audittrace.services.runtime_config.schema")

    class Anything(schema.ConfigSchema):  # type: ignore[misc, name-defined]
        def parse(self, document: Any) -> Any:
            return document

    return reader.RuntimeConfigReader(KEY, Anything(), **{"max_bytes": 64, **bounds})


class TestC2Point1Construction:
    def test_the_signature_is_the_ruled_one(self) -> None:
        reader = importlib.import_module("audittrace.services.runtime_config.reader")
        parameters = inspect.signature(reader.RuntimeConfigReader).parameters
        assert list(parameters) == [
            "key",
            "schema",
            "max_bytes",
            "refresh_s",
            "max_stale_s",
        ]
        assert [
            parameters[n].kind for n in ("max_bytes", "refresh_s", "max_stale_s")
        ] == [inspect.Parameter.KEYWORD_ONLY] * 3
        assert (
            parameters["max_bytes"].default,
            parameters["refresh_s"].default,
            parameters["max_stale_s"].default,
        ) == (inspect.Parameter.empty, 60, 300)

    @pytest.mark.parametrize(
        "bounds",
        [
            {"refresh_s": 60, "max_stale_s": 59.9},
            {"refresh_s": 301},
            {"max_bytes": 0},
            {"max_bytes": -1},
        ],
        ids=[
            "stale-under-refresh",
            "default-stale-under-refresh",
            "zero-bytes",
            "negative-bytes",
        ],
    )
    def test_a_bound_that_cannot_hold_is_a_value_error_at_construction(
        self, bounds: dict[str, Any]
    ) -> None:
        build_reader()
        with pytest.raises(ValueError):
            build_reader(**bounds)

    def test_the_smallest_bounds_that_hold_are_accepted(self) -> None:
        reader = build_reader(max_bytes=1, refresh_s=60, max_stale_s=60)
        assert (reader.key, reader.max_bytes, reader.refresh_s, reader.max_stale_s) == (
            KEY,
            1,
            60,
            60,
        )


class TestC2Point2StoreCallForm:
    def test_stat_and_read_go_through_to_thread_and_are_never_called_on_the_loop(
        self,
    ) -> None:
        tree = ast.parse(
            (ROOT / "services" / "runtime_config" / "reader.py").read_text()
        )
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
        threaded = {
            ast.unparse(n.args[0])
            for n in calls
            if ast.unparse(n.func) == "asyncio.to_thread" and n.args
        }
        assert threaded == {"store.stat_object", "store.read_object"}
        assert not [
            n.lineno for n in calls if ast.unparse(n.func).startswith("store.")
        ], "a direct store call blocks the event loop"


class TestC2Point3Parsing:
    def test_a_schema_error_is_a_value_error(self) -> None:
        errors = importlib.import_module("audittrace.services.runtime_config.errors")
        assert (
            issubclass(errors.SchemaError, ValueError)
            and errors.SchemaError is not ValueError
        )

    async def test_a_refused_document_keeps_no_value_not_even_the_last_valid_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        assert ((await cache.current()).outcome, (await cache.current()).value) == (
            "valid",
            "blue",
        )
        cache.obj.data = b'{"colour": "red", "extra": 1}'
        cache.test_clock.now += 60
        refused = await cache.current()
        assert (refused.outcome, refused.value, refused.served_from_cache) == (
            "invalid_schema",
            None,
            False,
        )


class TestC2Point5Snapshot:
    def test_the_snapshot_has_exactly_the_five_fields_and_is_frozen(self) -> None:
        snapshot = importlib.import_module(
            "audittrace.services.runtime_config.snapshot"
        )
        assert (
            tuple(f.name for f in dataclasses.fields(snapshot.ConfigSnapshot))
            == SNAPSHOT_FIELDS
        )
        one = snapshot.ConfigSnapshot(
            outcome="missing",
            value=None,
            sha256=None,
            etag=None,
            served_from_cache=False,
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            one.served_from_cache = True

    async def test_the_flag_is_true_only_while_a_failed_check_is_covered_by_the_last_valid_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        fresh = await cache.current()
        assert (fresh.outcome, fresh.served_from_cache) == ("valid", False)
        cache.test_clock.now += 30
        assert (
            (await cache.current()).served_from_cache is False
        )  # inside the period: nothing was asked, nothing failed
        cache.obj.data = ConnectionError("store down")
        cache.test_clock.now += 30
        covered = await cache.current()
        assert (
            covered.outcome,
            covered.value,
            covered.served_from_cache,
            covered.sha256,
        ) == ("valid", "blue", True, fresh.sha256)
        cache.test_clock.now += 10
        assert (
            await cache.current()
        ).served_from_cache is True  # the last check still is the failed one
        cache.test_clock.now += 230.1  # 300.1 s after the last successful check
        stale = await cache.current()
        assert (stale.outcome, stale.value, stale.served_from_cache) == (
            "stale",
            None,
            False,
        )
        cache.obj.data = GOOD
        cache.test_clock.now += 60
        back = await cache.current()
        assert (back.outcome, back.served_from_cache) == ("valid", False)

    async def test_a_store_failure_with_no_valid_value_ever_is_unreadable_and_not_from_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        cache.obj.data = ConnectionError("store down")
        first = await cache.current()
        assert (first.outcome, first.value, first.served_from_cache) == (
            "unreadable",
            None,
            False,
        )


class TestC2Point5TheCaller:
    async def test_the_route_logs_the_flag_and_the_row_keeps_its_three_keys(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Point 5: B6's row is unchanged (``{outcome, sha256, etag}``); the flag goes to the log."""
        reader = importlib.import_module("audittrace.services.runtime_config.reader")
        policy = importlib.import_module("audittrace.services.web_search.policy")
        clock = Clock()
        with caplog.at_level(logging.INFO), world(monkeypatch, hosts=("*",)) as web:
            monkeypatch.setattr(reader, "clock", clock)
            policy.READER.reset()
            assert post_search(client).status_code == 200
            web.policy.data = ConnectionError("store down")
            clock.now += 60
            assert post_search(client).status_code == 200
        flags = [
            r.__dict__["policy_served_from_cache"]
            for r in caplog.records
            if "policy_served_from_cache" in r.__dict__
        ]
        assert flags == [False, True]
        rows = sorted(await all_rows(), key=lambda r: r.id)
        assert [set(json.loads(r.web_search)["policy"]) for r in rows] == [
            {"outcome", "sha256", "etag"}
        ] * 2
        assert [json.loads(r.web_search)["policy"]["outcome"] for r in rows] == [
            "all",
            "all",
        ]


class TestC2OneRefreshAtATime:
    async def test_two_concurrent_first_calls_make_one_stat_and_one_read_and_both_get_the_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        first, second = await asyncio.gather(cache.current(), cache.current())
        assert (cache.obj.stats, cache.obj.reads) == (1, 1)
        assert (first.outcome, first.value, second.outcome, second.value) == (
            "valid",
            "blue",
            "valid",
            "blue",
        )

    async def test_two_concurrent_calls_after_the_period_make_one_stat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        await cache.current()
        changed = b'{"colour": "red"}'
        cache.obj.data = changed
        cache.test_clock.now += 60
        snapshots = await asyncio.gather(*(cache.current() for _ in range(8)))
        assert (cache.obj.stats, cache.obj.reads) == (2, 2), (
            "eight callers, one refresh"
        )
        assert {s.outcome for s in snapshots} == {"valid"} and {
            s.value for s in snapshots
        } <= {"blue", "red"}
        assert (await cache.current()).value == "red" and cache.obj.stats == 2


class TestC5DerivedProbes:
    def test_the_constant_is_the_pinned_tuple(self) -> None:
        resolver = importlib.import_module("audittrace.services.web_search.resolver")
        assert tuple(resolver.REFUSED_IPV4_NETWORKS) == REFUSED_IPV4_NETWORKS

    def test_every_derived_probe_is_refused_and_every_neighbour_passes(self) -> None:
        resolver = importlib.import_module("audittrace.services.web_search.resolver")
        inside, outside = derived_probes(resolver.REFUSED_IPV4_NETWORKS)
        assert len(inside) == 2 * len(REFUSED_IPV4_NETWORKS)
        wrong = [
            a
            for a in (*inside, *HAND_REFUSED)
            if resolver.address_refused(a) is not True
        ]
        wrong += [
            a
            for a in (*outside, *HAND_PUBLIC)
            if resolver.address_refused(a) is not False
        ]
        assert wrong == []
        # inside the constant and ``is_global`` for the standard library: the constant decides
        for address in CONSTANT_ONLY:
            assert ipaddress.ip_address(address).is_global is True, address
            assert resolver.address_refused(address) is True, address

    def test_the_rule_and_the_constant_agree_over_the_ipv4_sweep(self) -> None:
        """Both directions: an address the rule refuses outside the constant is one the
        NetworkPolicy would let through; an address inside it that the rule passes is one
        the NetworkPolicy alone would stop."""
        resolver = importlib.import_module("audittrace.services.web_search.resolver")
        blocks = sorted(
            (int(n[0]), int(n[-1]))
            for n in ipaddress.collapse_addresses(
                ipaddress.ip_network(n) for n in resolver.REFUSED_IPV4_NETWORKS
            )
        )
        starts = [b[0] for b in blocks]

        def in_constant(value: int) -> bool:
            at = bisect.bisect_right(starts, value) - 1
            return at >= 0 and value <= blocks[at][1]

        probes = wrong = 0
        examples: list[str] = []
        for value in sweep_probes(resolver.REFUSED_IPV4_NETWORKS):
            probes += 1
            if resolver.address_refused(
                str(ipaddress.IPv4Address(value))
            ) is not in_constant(value):
                wrong += 1
                examples += (
                    [str(ipaddress.IPv4Address(value))] if len(examples) < 5 else []
                )
        assert probes > 500_000 and (wrong, examples) == (0, [])

    async def test_the_route_uses_the_constant_not_only_the_standard_library(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """192.0.0.9 is ``is_global`` on both interpreters and inside the constant: only a
        route that asks ``address_refused`` refuses it."""
        assert ipaddress.ip_address("192.0.0.9").is_global is True
        with world(monkeypatch, addresses={"pages.example": ["192.0.0.9"]}) as web:
            response = post_search(client)
            assert web.page_requests() == [] and web.dialled == []
        assert response.status_code == 200, response.text
        assert [p["fetch"] for p in response.json()["pages"]] == ["refused_address"]


class TestC6OneModuleListOneEngine:
    @pytest.mark.parametrize("case", sorted(STAND_INS))
    def test_control_the_engine_reports_the_stand_in(self, case: str) -> None:
        name, source, expected = STAND_INS[case]
        assert [v for v in violations(source, name) if expected in v], violations(
            source, name
        )

    def test_control_a_clean_module_with_the_seam_has_no_violation(self) -> None:
        name, source = CLEAN
        assert violations(source, name) == []

    def test_the_list_holds_every_new_module_the_three_of_the_gate_included(
        self,
    ) -> None:
        names = {str(p.relative_to(ROOT)) for p in new_modules()}
        assert {
            "web_fetcher.py",
            "routes/web_search_policy.py",
            "routes/web_search.py",
            "services/runtime_config/reader.py",
            "services/runtime_config/store.py",
        } <= names
        on_disk = {
            str(p.relative_to(ROOT))
            for package in PACKAGES
            for p in (ROOT / package).glob("*.py")
        } | set(SINGLE_FILES)
        assert names == on_disk

    def test_no_new_module_breaks_a_rule(self) -> None:
        found = [
            v for path in new_modules() for v in violations(path.read_text(), path.name)
        ]
        assert found == []

    def test_no_web_search_test_keeps_a_file_list_of_its_own(self) -> None:
        """One list: a guard that globs for itself is a guard that can miss a module."""
        tests = Path(__file__).parent
        own = []
        for path in sorted(
            [
                *tests.glob("test_*web_search*.py"),
                *tests.glob("bff/test_*web_search*.py"),
            ]
        ):
            own += [
                f"{path.name}:{n.lineno}"
                for n in ast.walk(ast.parse(path.read_text()))
                if isinstance(n, ast.Call)
                and ast.unparse(n.func).endswith((".glob", ".rglob", ".iterdir"))
                and path.name != Path(__file__).name
            ]
        assert own == []
