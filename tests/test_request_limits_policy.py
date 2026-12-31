"""IR-1 ADDENDUM-5 and ADDENDUM-6 -- the request limits are ONE runtime policy of the memory server.

Every test is behavioural and names what breaks it. The numbers are typed ONCE, here, as the
contract; the service and the BFF are compared with them, never with each other's source.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import json
from collections.abc import Iterator
from typing import Any

import pytest

from audittrace import config
from audittrace.config import Settings
from tests._chart_cells import render_cell
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import UPLOAD_SCOPE, USER

ROUTE, EFFECTIVE = "/system/request-limits/policy", "/system/request-limits/effective"
POLICY_KEY, POLICY_MAX_BYTES = "policy/request-limits/policy.json", 65536
BFF_ID = "spiffe://cluster.local/ns/audittrace/sa/audittrace-librechat-bff"
SELF_ID = "spiffe://cluster.local/ns/audittrace/sa/audittrace-memory-server"
NOT_VALID = (
    "missing",
    "unreadable",
    "invalid_json",
    "invalid_schema",
    "too_large",
    "stale",
)
#: The ruled numbers (ADDENDUM-5 section 6): the built-in defaults, in document order.
RULED = {
    "memory_max_body_bytes": 68_157_440,
    "json_max_body_bytes": 26_214_400,
    "console_files_max_body_bytes": 5_242_880,
    "image_request_max_bytes": 51_048_576,
    "body_idle_timeout_seconds": 30,
    "body_total_timeout_seconds": 330,
    "max_bodies_in_flight": 64,
    "max_bodies_in_flight_per_user": 8,
    "image_uploads_in_flight_per_user": 2,
    "upstream_max_connections": 100,
    "upstream_acquire_timeout_seconds": 5,
    "console_discard_timeout_seconds": 30,
    "console_discard_max_bytes": 204_194_304,
    "image_file_max_bytes": 25_000_000,
    "image_max_files": 20,
    "image_max_parts": 1_000,
    "image_request_places": 4,
    "image_body_timeout_seconds": 300,
    "model_catalogue_max_bytes": 65536,
    "model_catalogue_refresh_seconds": 60,
    "model_catalogue_max_stale_seconds": 3600,
    "model_catalogue_cold_wait_seconds": 5,
}
DOCUMENT = {"version": 1, **RULED}
#: The most a field may be set to (ADDENDUM-6 section 9): a byte ceiling or a count is not
#: accepted above the largest value that was measured. Typed once, here, as the contract.
MOST = {
    "memory_max_body_bytes": 68_157_440,
    "json_max_body_bytes": 68_157_440,
    "console_files_max_body_bytes": 68_157_440,
    "image_request_max_bytes": 51_048_576,
    "body_idle_timeout_seconds": 3600,
    "body_total_timeout_seconds": 7200,
    "max_bodies_in_flight": 64,
    "max_bodies_in_flight_per_user": 64,
    "image_uploads_in_flight_per_user": 4,
    "upstream_max_connections": 100,
    "upstream_acquire_timeout_seconds": 60,
    "console_discard_timeout_seconds": 300,
    "console_discard_max_bytes": 204_194_304,
    "image_file_max_bytes": 25_000_000,
    "image_max_files": 20,
    "image_max_parts": 1_000,
    "image_request_places": 4,
    "image_body_timeout_seconds": 3600,
    "model_catalogue_max_bytes": 65536,
    "model_catalogue_refresh_seconds": 3600,
    "model_catalogue_max_stale_seconds": 3600,
    "model_catalogue_cold_wait_seconds": 60,
}
#: The five image settings that stay, as the SOURCE of five built-in defaults (ADDENDUM-6 B3).
DEFAULT_SOURCES = {
    "image_ingest_max_request_bytes": "image_request_max_bytes",
    "image_ingest_max_bytes": "image_file_max_bytes",
    "image_ingest_max_files": "image_max_files",
    "image_ingest_request_concurrency": "image_request_places",
    "image_ingest_body_timeout_seconds": "image_body_timeout_seconds",
}
#: No workload is given any of these by the chart (the sixth has no field; it goes with the streaming reader).
REPLACED_SETTINGS = {*DEFAULT_SOURCES, "image_ingest_intake_concurrency"}


def _mod(name: str) -> Any:
    return importlib.import_module(f"audittrace.{name}")


def _install(
    monkeypatch: pytest.MonkeyPatch, outcome: str = "valid", **over: int
) -> None:
    policy = _mod("services.request_limits.policy")
    value = (
        _mod("services.request_limits.schema")
        .RequestLimitsSchema()
        .parse({**DOCUMENT, **over})
        if outcome == "valid"
        else None
    )
    snapshot = _mod("services.runtime_config.snapshot").ConfigSnapshot(
        outcome, value, "a" * 64 if value else None, None, False
    )

    async def current(*, fresh: bool = False) -> Any:
        return policy.HELD.apply(policy.effective(snapshot))

    monkeypatch.setattr(policy, "current", current)


@pytest.fixture(autouse=True)
def _nothing_held() -> Iterator[None]:
    """Every test starts as a process that has read no policy."""
    policy = _mod("services.request_limits.policy")
    holders = [
        policy.READER,
        *([policy.HELD] if hasattr(policy, "HELD") else []),
    ]  # no HELD before ADDENDUM-6: the tests then fail on behaviour, not here
    for holder in holders:
        holder.reset()
    yield
    for holder in holders:
        holder.reset()


def test_the_defaults_are_the_ruled_numbers_in_this_order() -> None:
    """Breaks if a default drifts from the ruling, or a field is added without a ruling."""
    value = _mod("services.request_limits.value")
    assert dataclasses.asdict(value.DEFAULTS) == RULED
    assert list(dataclasses.asdict(value.DEFAULTS)) == list(RULED)


def test_the_key_the_size_bound_and_the_reader_contract() -> None:
    policy = _mod("services.request_limits.policy")
    assert (policy.POLICY_KEY, policy.POLICY_MAX_BYTES) == (
        POLICY_KEY,
        POLICY_MAX_BYTES,
    )
    reader = policy.READER
    assert (reader.key, reader.max_bytes, reader.refresh_s, reader.max_stale_s) == (
        POLICY_KEY,
        POLICY_MAX_BYTES,
        60,
        300,
    )


def test_the_ruled_document_is_valid_and_parses_to_the_defaults() -> None:
    value = _mod("services.request_limits.value")
    assert (
        _mod("services.request_limits.schema").RequestLimitsSchema().parse(DOCUMENT)
        == value.DEFAULTS
    )


def _without(name: str) -> dict[str, Any]:
    return {k: v for k, v in DOCUMENT.items() if k != name}


INVALID: dict[str, Any] = {
    "not_an_object": [1],
    "no_version": _without("version"),
    "version_2": {**DOCUMENT, "version": 2},
    "version_true": {**DOCUMENT, "version": True},
    "an_unknown_key": {**DOCUMENT, "extra": 1},
    **{f"missing_{name}": _without(name) for name in RULED},
    **{f"zero_{name}": {**DOCUMENT, name: 0} for name in RULED},
    **{f"negative_{name}": {**DOCUMENT, name: -1} for name in RULED},
    **{f"text_{name}": {**DOCUMENT, name: str(RULED[name])} for name in RULED},
    **{f"bool_{name}": {**DOCUMENT, name: True} for name in RULED},
    **{f"float_{name}": {**DOCUMENT, name: float(RULED[name])} for name in RULED},
    **{f"huge_{name}": {**DOCUMENT, name: 2**40} for name in RULED},
    # what one field owes another
    "bodies_not_below_upstream": {**DOCUMENT, "max_bodies_in_flight": 100},
    "per_user_above_all": {
        **DOCUMENT,
        "max_bodies_in_flight": 10,
        "max_bodies_in_flight_per_user": 11,
    },
    "image_per_user_above_places": {
        **DOCUMENT,
        "image_request_places": 1,
        "image_uploads_in_flight_per_user": 2,
    },
    "file_above_request": {
        **DOCUMENT,
        "image_request_max_bytes": 1000,
        "image_file_max_bytes": 1001,
        "console_discard_max_bytes": 1000,
    },
    "discard_below_request": {**DOCUMENT, "console_discard_max_bytes": 51_048_575},
    "bodies_at_upstream": {
        **DOCUMENT,
        "max_bodies_in_flight": 10,
        "max_bodies_in_flight_per_user": 8,
        "upstream_max_connections": 10,
    },
    "console_files_above_a_lowered_memory": {
        **DOCUMENT,
        "memory_max_body_bytes": 1000,
        "console_files_max_body_bytes": 1001,
    },
    "parts_below_files": {**DOCUMENT, "image_max_parts": 19},
    "catalogue_stale_below_three_refreshes": {
        **DOCUMENT,
        "model_catalogue_refresh_seconds": 101,
        "model_catalogue_max_stale_seconds": 302,
    },
    # nothing above what was measured
    **{
        f"one_above_the_most_{name}": {**DOCUMENT, name: MOST[name] + 1}
        for name in RULED
    },
    "total_not_above_image_timeout": {**DOCUMENT, "body_total_timeout_seconds": 300},
    "idle_above_total": {**DOCUMENT, "body_idle_timeout_seconds": 331},
    "console_files_above_memory": {
        **DOCUMENT,
        "console_files_max_body_bytes": 68_157_441,
    },
    # what the BFF may not promise beyond the memory server
    "memory_above_the_server": {**DOCUMENT, "memory_max_body_bytes": 68_157_441},
    "json_above_the_server": {**DOCUMENT, "json_max_body_bytes": 26_214_401},
}


@pytest.mark.parametrize("document", list(INVALID.values()), ids=list(INVALID))
def test_a_violation_is_a_schema_error(document: Any) -> None:
    """Breaks if a bound or a cross-field rule is dropped: each case is one rule."""
    with pytest.raises(_mod("services.runtime_config.errors").SchemaError):
        _mod("services.request_limits.schema").RequestLimitsSchema().parse(document)


@pytest.mark.parametrize("name", list(RULED))
def test_one_at_each_end_of_its_own_bounds_is_valid_or_only_breaks_a_cross_rule(
    name: str,
) -> None:
    """Control for the bounds: the default itself is inside them, for every field."""
    schema = _mod("services.request_limits.schema")
    least, most = schema.BOUNDS[name]
    assert least <= RULED[name] <= most
    assert set(schema.BOUNDS) == set(RULED)
    assert most == MOST[name]


CONTROLS = {
    "per_user_at_all": {
        "max_bodies_in_flight": 10,
        "max_bodies_in_flight_per_user": 10,
    },
    "image_per_user_at_places": {
        "image_request_places": 1,
        "image_uploads_in_flight_per_user": 1,
    },
    "file_at_request": {
        "image_request_max_bytes": 1000,
        "image_file_max_bytes": 1000,
        "console_discard_max_bytes": 1000,
    },
    "discard_at_request": {"console_discard_max_bytes": 51_048_576},
    "parts_at_files": {"image_max_parts": 20},
    "catalogue_stale_at_three_refreshes": {
        "model_catalogue_refresh_seconds": 100,
        "model_catalogue_max_stale_seconds": 300,
    },
    "deadlines_raised": {
        "body_idle_timeout_seconds": 3600,
        "body_total_timeout_seconds": 7200,
        "image_body_timeout_seconds": 3600,
    },
}


@pytest.mark.parametrize("over", list(CONTROLS.values()), ids=list(CONTROLS))
def test_control_the_edge_of_each_new_rule_is_valid(over: dict[str, int]) -> None:
    """Breaks if a rule refuses its own edge (the invalid cases above would pass for the wrong reason)."""
    parsed = (
        _mod("services.request_limits.schema")
        .RequestLimitsSchema()
        .parse({**DOCUMENT, **over})
    )
    assert dataclasses.asdict(parsed) == {**RULED, **over}


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("memory_max_body_bytes", "/memory/upload"),
        ("json_max_body_bytes", "/memory/episodic"),
    ],
)
def test_the_bff_may_not_promise_more_than_the_memory_server_accepts(
    monkeypatch: pytest.MonkeyPatch, field: str, path: str
) -> None:
    """Breaks if either rule is dropped. The range of the field no longer reaches past the
    server's default ceiling (ADDENDUM-6 S8), so the rule is shown where a deployment has a
    LOWER ceiling of its own: there the default document itself must be refused."""
    schema = _mod("services.request_limits.schema")
    monkeypatch.setattr(
        schema,
        "request_body_ceiling",
        lambda asked: RULED[field] - 1 if asked == path else 10**12,
    )
    with pytest.raises(_mod("services.runtime_config.errors").SchemaError):
        schema.RequestLimitsSchema().parse(DOCUMENT)
    monkeypatch.setattr(
        schema,
        "request_body_ceiling",
        lambda asked: RULED[field] if asked == path else 10**12,
    )
    assert (
        schema.RequestLimitsSchema().parse(DOCUMENT)
        == _mod("services.request_limits.value").DEFAULTS
    )


# --- ADDENDUM-6 S2: a policy that cannot be read never LIFTS a limit --------------------------------


class Store:
    """The object store as the reader sees it: one document, or none, or down."""

    def __init__(self) -> None:
        self.data: bytes | None = None
        self.version = 0
        self.down = False
        self.now = 1000.0

    def put(self, data: bytes | None = None, **over: int) -> None:
        self.data = json.dumps({**DOCUMENT, **over}).encode() if data is None else data
        self.version += 1

    def stat_object(self, key: str) -> str | None:
        if self.down:
            raise OSError("the store is down")
        return None if self.data is None else f"etag-{self.version}"

    def read_object(self, key: str, max_bytes: int) -> bytes:
        if self.down or self.data is None:
            raise OSError("the store is down")
        return self.data


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    held = Store()
    seam = _mod("services.runtime_config.store")
    monkeypatch.setattr(seam, "stat_object", held.stat_object)
    monkeypatch.setattr(seam, "read_object", held.read_object)
    monkeypatch.setattr(
        _mod("services.runtime_config.reader"), "clock", lambda: held.now
    )
    return held


def _read(store: Store, after: float = 60) -> tuple[str, dict[str, int]]:
    """The policy's own ``current()`` through the REAL reader, ``after`` seconds later."""
    policy = _mod("services.request_limits.policy")
    store.now += after
    in_force = asyncio.run(policy.current())
    assert dataclasses.asdict(policy.in_force()) == dataclasses.asdict(
        in_force.limits
    )  # the two reads agree
    return in_force.outcome, dataclasses.asdict(in_force.limits)


LOWERED = {
    "image_max_files": 5,
    "max_bodies_in_flight": 16,
    "body_idle_timeout_seconds": 60,
}  # two lowered, one deadline raised
#: Under any outcome but valid: the lower of the last valid policy and the default, field by field.
KEPT = {
    **RULED,
    "image_max_files": 5,
    "max_bodies_in_flight": 16,
    "body_idle_timeout_seconds": 30,
}


def test_a_store_outage_longer_than_the_stale_bound_never_lifts_a_limit(
    store: Store,
) -> None:
    """Breaks if a store that stays down for more than ``max_stale_s`` (300 s) puts the defaults
    back: the administrator's lowered limits would be lifted by an outage (gate S2)."""
    store.put(**LOWERED)
    assert _read(store) == ("valid", {**RULED, **LOWERED})
    store.down = True
    seen = [
        (_read(store, after)) for after in (60, 60, 60, 60, 60, 1, 60, 3600, 86_400)
    ]
    assert [outcome for outcome, _ in seen] == ["valid"] * 5 + [
        "stale"
    ] * 4  # served from the cache up to 300 s, then stale
    assert [limits for _, limits in seen[:5]] == [{**RULED, **LOWERED}] * 5
    assert [limits for _, limits in seen[5:]] == [KEPT] * 4
    store.down = False
    assert _read(store) == ("valid", {**RULED, **LOWERED})


BROKEN = {
    "missing": lambda s: setattr(s, "data", None),
    "invalid_json": lambda s: s.put(b"{not json"),
    "invalid_schema": lambda s: s.put(
        json.dumps({**DOCUMENT, "max_bodies_in_flight": 0}).encode()
    ),
    "too_large": lambda s: s.put(b" " * (POLICY_MAX_BYTES + 1)),
}


@pytest.mark.parametrize(
    "state", ["missing", "invalid_json", "invalid_schema", "too_large"]
)
def test_a_policy_that_is_deleted_or_broken_never_lifts_a_limit(
    store: Store, state: str
) -> None:
    """Breaks if deleting the file, or storing one that does not parse, lifts what the last
    valid policy lowered. Putting the defaults back is a WRITE of the defaults."""
    store.put(**LOWERED)
    assert _read(store)[0] == "valid"
    BROKEN[state](store)
    assert _read(store) == (state, KEPT)
    assert _read(store, 86_400) == (state, KEPT)
    store.put()  # the administrator stores the defaults
    assert _read(store) == ("valid", RULED)


def test_only_a_valid_policy_raises_a_number_and_it_does_so_at_once(
    store: Store,
) -> None:
    store.put(image_max_files=5)
    assert _read(store)[1]["image_max_files"] == 5
    store.put(image_max_files=10)
    assert _read(store) == ("valid", {**RULED, "image_max_files": 10})


@pytest.mark.parametrize(
    "state", ["missing", "invalid_json", "invalid_schema", "too_large", "down"]
)
def test_a_process_that_never_read_a_valid_policy_has_the_defaults(
    store: Store, state: str
) -> None:
    """The named residual: there is no last valid policy to keep, in a process that started
    while the policy could not be read. Breaks if such a process stops serving or invents limits."""
    if state == "down":
        store.down = True
    else:
        BROKEN[state](store)
    outcome, limits = _read(store)
    assert (outcome, limits) == ("unreadable" if state == "down" else state, RULED)


# --- ADDENDUM-6 B3: five settings are the source of five defaults; the use sites read the policy ---


def test_the_five_image_settings_are_the_source_of_their_defaults(
    monkeypatch: pytest.MonkeyPatch, store: Store
) -> None:
    """Breaks if a setting stops being the default of its field (the ADDENDA 1-3 tests set
    these settings), or if a stored policy does not override it."""
    policy = _mod("services.request_limits.policy")
    assert {s: Settings.model_fields[s].default for s in DEFAULT_SOURCES} == {
        s: RULED[f] for s, f in DEFAULT_SOURCES.items()
    }
    changed = {
        "image_ingest_max_request_bytes": 4096,
        "image_ingest_max_bytes": 2048,
        "image_ingest_max_files": 7,
        "image_ingest_request_concurrency": 3,
        "image_ingest_body_timeout_seconds": 11,
    }
    for setting, value in changed.items():
        monkeypatch.setenv(f"AUDITTRACE_{setting.upper()}", str(value))
    config.get_settings.cache_clear()
    try:
        expected = {**RULED, **{DEFAULT_SOURCES[s]: v for s, v in changed.items()}}
        assert dataclasses.asdict(policy.defaults()) == expected
        assert _read(store) == ("missing", expected)
        store.put(image_max_files=3)
        assert _read(store) == (
            "valid",
            {**RULED, "image_max_files": 3},
        )  # the stored policy wins, whole
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()


def test_the_request_ceiling_and_the_places_are_read_from_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a use site still reads its setting: a policy lowered at run time changes the
    answer of the next request with no restart."""
    ceiling = _mod("services.memory_write_limit").request_body_ceiling
    gate = _mod("image_request_gate")
    assert ceiling("/memory/images") == RULED["image_request_max_bytes"]
    _install(
        monkeypatch,
        "valid",
        image_request_max_bytes=4096,
        image_file_max_bytes=4096,
        console_discard_max_bytes=4096,
        image_request_places=1,
        image_uploads_in_flight_per_user=1,
    )
    policy = _mod("services.request_limits.policy")

    async def two_requests() -> list[str]:
        await policy.current()
        order: list[str] = []
        first_in, let_go = asyncio.Event(), asyncio.Event()

        async def app(scope: Any, receive: Any, send: Any) -> None:
            order.append("in:" + scope["id"])
            first_in.set()
            await let_go.wait()
            order.append("out:" + scope["id"])

        gates = gate.ImageRequestGate()

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None: ...

        async with asyncio.TaskGroup() as both:
            both.create_task(
                gates.serve(
                    app, {"type": "http", "id": "a", "state": {}}, receive, send
                )
            )
            await first_in.wait()
            both.create_task(
                gates.serve(
                    app, {"type": "http", "id": "b", "state": {}}, receive, send
                )
            )
            for _ in range(20):
                await asyncio.sleep(0)
            order.append("b is still outside")
            let_go.set()
        return order

    assert asyncio.run(two_requests()) == [
        "in:a",
        "b is still outside",
        "out:a",
        "in:b",
        "out:b",
    ]
    assert ceiling("/memory/images") == 4096


@pytest.mark.parametrize("outcome", NOT_VALID)
def test_every_outcome_that_is_not_valid_gives_the_defaults(outcome: str) -> None:
    """Fail SAFE: breaks if a missing or broken policy lifts a limit or stops the service."""
    policy = _mod("services.request_limits.policy")
    snapshot = _mod("services.runtime_config.snapshot").ConfigSnapshot(
        outcome, None, None, None, False
    )
    in_force = policy.effective(snapshot)
    assert (dataclasses.asdict(in_force.limits), in_force.outcome, in_force.sha256) == (
        RULED,
        outcome,
        None,
    )


def test_the_policy_is_read_and_written_by_the_administrator_only(
    app: Any, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, "missing")
    methods = {m.upper() for m in app.openapi()["paths"].get(ROUTE, {})}
    assert methods == {"GET", "PUT"}
    with identity(USER, UPLOAD_SCOPE):
        refused = [
            client.put(ROUTE, json=DOCUMENT, headers=bearer(USER)),
            client.get(ROUTE, headers=bearer(USER)),
        ]
    assert [r.status_code for r in refused] == [403, 403] and all(
        "audittrace:admin" in r.text for r in refused
    )
    with identity(USER, "audittrace:admin"):
        read = client.get(ROUTE, headers=bearer(USER))
    assert (read.status_code, read.json()) == (
        200,
        {"outcome": "missing", "sha256": None, "limits": RULED},
    )


@pytest.mark.parametrize(
    ("stored", "status", "order"),
    [(7, 200, ["row:success", "write"]), (None, 503, ["row:success", "row:failed"])],
    ids=["recorded", "not_recorded"],
)
def test_a_policy_write_is_recorded_before_it_is_stored(
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    stored: int | None,
    status: int,
    order: list[str],
) -> None:
    """Breaks if the file is written without its audit row, or before it."""
    route = _mod("routes.request_limits_policy")
    _install(monkeypatch, "missing")
    seen: list[str] = []
    records: list[Any] = []

    async def persist(*args: Any, **kwargs: Any) -> int | None:
        seen.append(f"row:{kwargs['status']}")
        records.append(json.loads(kwargs["web_search"]))
        assert kwargs["event_class"] == "policy_change"
        return stored

    def write(key: str, data: bytes) -> str:
        seen.append("write")
        assert (key, json.loads(data)) == (
            POLICY_KEY,
            {**DOCUMENT, "max_bodies_in_flight_per_user": 4},
        )
        return "etag"

    monkeypatch.setattr(route, "_persist_interaction", persist)
    monkeypatch.setattr(route.store, "write_object", write)
    with identity(USER, "audittrace:admin"):
        answer = client.put(
            ROUTE,
            json={**DOCUMENT, "max_bodies_in_flight_per_user": 4},
            headers=bearer(USER),
        )
    assert (answer.status_code, seen) == (status, order), answer.text
    assert (
        records[0]["kind"],
        records[0]["old"],
        records[0]["document"]["max_bodies_in_flight_per_user"],
    ) == ("request_limits_policy_change", {"outcome": "missing", "sha256": None}, 4)
    if status == 200:
        assert (
            set(answer.json()) == {"outcome", "sha256", "etag", "previous_sha256"}
            and len(answer.json()["sha256"]) == 64
        )
    else:
        assert answer.json()["code"] == "request_limits_policy_not_recorded"


@pytest.mark.parametrize(
    "case",
    [
        "an_unknown_key",
        "missing_image_max_files",
        "zero_max_bodies_in_flight",
        "bodies_not_below_upstream",
        "json_above_the_server",
    ],
)
def test_an_invalid_policy_is_refused_400_stored_nowhere_and_leaves_one_failed_row(
    client: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    route = _mod("routes.request_limits_policy")
    _install(monkeypatch, "missing")
    rows: list[tuple[str, str | None]] = []

    async def persist(*args: Any, **kwargs: Any) -> int | None:
        rows.append((kwargs["status"], kwargs["failure_class"]))
        return 1

    monkeypatch.setattr(route, "_persist_interaction", persist)
    monkeypatch.setattr(
        route.store,
        "write_object",
        lambda key, data: pytest.fail("an invalid policy was stored"),
    )
    with identity(USER, "audittrace:admin"):
        answer = client.put(ROUTE, json=INVALID[case], headers=bearer(USER))
    assert (answer.status_code, answer.json()["code"]) == (
        400,
        "request_limits_policy_invalid",
    ), answer.text
    assert rows == [("failed", "request_limits_policy_invalid")]


def test_the_bff_read_does_not_exist_until_its_reader_is_named(
    app: Any, client: Any
) -> None:
    """Breaks if the numbers are served to any caller of a deployment without a STRICT mesh."""
    assert Settings.model_fields["request_limits_reader"].default == ""
    assert EFFECTIVE not in app.openapi()["paths"]
    assert client.get(EFFECTIVE).status_code == 404


def _peer(uri: str) -> dict[str, str]:
    return {
        "X-Forwarded-Client-Cert": f'By={SELF_ID};Hash={"9f" * 32};Subject="";URI={uri}'
    }


def test_the_bff_reads_what_is_in_force_as_itself_and_nobody_else_does(
    test_container: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if another workload, or a caller with no peer identity, is given the numbers; and
    if the BFF needs a user's token to learn them (it asks before any user is known)."""
    from fastapi.testclient import TestClient

    from audittrace import dependencies
    from audittrace.server import create_app

    monkeypatch.setenv("AUDITTRACE_REQUEST_LIMITS_READER", BFF_ID)
    config.get_settings.cache_clear()
    dependencies.container = test_container
    _install(monkeypatch, "valid", max_bodies_in_flight_per_user=4)
    with TestClient(create_app()) as client:
        mine = client.get(EFFECTIVE, headers=_peer(BFF_ID))
        others = [
            client.get(EFFECTIVE, headers=_peer(BFF_ID + "-other")),
            client.get(EFFECTIVE),
            client.get("/system/request-limits%2Feffective", headers=_peer(BFF_ID)),
        ]
    config.get_settings.cache_clear()
    assert (mine.status_code, mine.json()) == (
        200,
        {
            "outcome": "valid",
            "sha256": "a" * 64,
            "limits": {**RULED, "max_bodies_in_flight_per_user": 4},
        },
    )
    assert [r.status_code for r in others] == [403, 403, 404] and all(
        "limits" not in r.text for r in others
    )


def test_the_bff_knows_the_same_fields_with_the_same_defaults() -> None:
    """The BFF's built-in defaults are the server's, by equality: breaks on any drift."""
    bff_limits = importlib.import_module("bff.request_limits")
    mine = dataclasses.asdict(bff_limits.DEFAULTS)
    assert mine == {name: RULED[name] for name in mine} and set(mine) <= set(RULED)
    assert (
        bff_limits.parse(RULED) == bff_limits.DEFAULTS
    )  # the BFF takes the server's answer as it is


def test_no_limit_is_a_setting_of_the_bff_and_no_field_is_a_setting_of_the_server() -> (
    None
):
    """Breaks if a field of the policy comes back as a setting under its own name, on either
    service. (The five image settings of the memory server stay: they are default sources.)"""
    assert set(RULED) & set(Settings.model_fields) == set()
    assert (
        set(RULED) & set(importlib.import_module("bff.config").Settings.model_fields)
        == set()
    )


@pytest.mark.parametrize("cell", ["c0-defaults", "c4-vault-console"])
def test_the_chart_renders_no_limit(cell: str) -> None:
    """Breaks if a limit comes back as a chart value: no container of any workload is given
    an environment variable named after a field, or after the settings the fields replace."""
    replaced = {name.upper() for name in REPLACED_SETTINGS}
    seen = 0
    for document in render_cell(cell):
        if document.get("kind") not in {"Deployment", "StatefulSet"}:
            continue
        for container in document["spec"]["template"]["spec"]["containers"]:
            names = {e["name"].upper() for e in container.get("env", [])}
            seen += len(names)
            assert (
                sorted(
                    n
                    for n in names
                    if any(n.endswith(field.upper()) for field in RULED)
                )
                == []
            )
            assert (
                sorted(n for n in names if any(n.endswith(field) for field in replaced))
                == []
            )
    assert seen > 100  # control: the cell rendered its workloads
