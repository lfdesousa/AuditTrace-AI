"""B6 WEB-SEARCH-AUDITED ADDENDUM-1 -- the read policy is a FILE in object storage
(operator rulings of 2026-12-15, safeguards (a) to (e)). RED at base.

``"hosts": ["*"]`` = every public host; a list = only those hosts; an EMPTY list = no host.
Anything else than a valid document means snippets only: never "all".

The reader is a SHARED component, ``audittrace.services.runtime_config`` (orchestrator
note of 2026-12-15: the image-store sources file reuses it). It is generic over a schema;
``TestTheSharedReader`` drives it with a schema that is NOT the web-search one. The store
is reached through two seams (``runtime_config.store.stat_object(key)`` -> ETag or None,
``read_object(key, max_bytes)`` -> bytes) and the reader takes its time from
``runtime_config.reader.clock``: no test here waits on a wall clock.
"""

from __future__ import annotations

import ast
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

import audittrace
from audittrace.integrity import verify_content_hash
from tests._evidence_rig import AUDIT_SCOPE, all_rows, bearer, identity
from tests._web_search_modules import new_modules as _all_new_modules
from tests._web_search_rig import (
    PUBLIC_V4,
    FakePolicyObject,
    policy_bytes,
    post_search,
    sha256,
    world,
)

ROOT = Path(audittrace.__file__).parent / "services" / "web_search"
SHARED = Path(audittrace.__file__).parent / "services" / "runtime_config"
GENERIC_OUTCOMES = {
    "valid",
    "missing",
    "unreadable",
    "invalid_json",
    "invalid_schema",
    "too_large",
    "stale",
}
OUTCOMES = {
    "all",
    "listed",
    "none",
    "off",
    "missing",
    "unreadable",
    "invalid_json",
    "invalid_schema",
    "too_large",
    "stale",
}
READS_PAGES = {"all", "listed"}
ADMIN = "00000000-0000-4000-8000-0000000000c3"
POLICY_PATH = "/system/web-search/read-policy"


def doc(**changes: Any) -> bytes:
    base: dict[str, Any] = {"schema": 1, "read_pages": True, "hosts": ["pages.example"]}
    base.update(changes)
    return json.dumps({k: v for k, v in base.items() if v is not ...}).encode()


INVALID_SCHEMA: list[bytes] = [
    doc(schema=2),
    doc(schema=...),
    doc(read_pages=...),
    doc(hosts=...),
    doc(read_pages="yes"),
    doc(hosts="*"),
    doc(hosts=["*", "pages.example"]),
    doc(hosts=["*.example.org"]),
    doc(hosts=["Pages.Example"]),
    doc(hosts=["pages.example."]),
    doc(hosts=["pages.example:443"]),
    doc(hosts=["https://pages.example"]),
    doc(hosts=["93.184.216.34"]),
    doc(hosts=["::1"]),
    doc(hosts=["2130706433"]),
    doc(hosts=["bücher.example"]),
    doc(hosts=["pages.example", "pages.example"]),
    doc(hosts=[7]),
    doc(hosts=[f"h{i}.example" for i in range(501)]),
    doc(comment="unknown keys are refused"),
    b"[]",
    b'"*"',
]


DOCUMENT_CASES: list[tuple[bytes, str, list[str]]] = [
    (doc(hosts=["*"]), "all", ["*"]),
    (doc(), "listed", ["pages.example"]),
    (
        doc(hosts=["b.example", "a.example", "xn--bcher-kva.example"]),
        "listed",
        ["a.example", "b.example", "xn--bcher-kva.example"],
    ),
    (doc(hosts=[]), "none", []),
    (doc(read_pages=False), "off", []),
    (doc(read_pages=False, hosts=["*"]), "off", []),
    (b"{not json", "invalid_json", []),
    (b"", "invalid_json", []),
    (b"\xff\xfe", "invalid_json", []),
    (doc(hosts=["a.example"]) + b" " * 65536, "too_large", []),
    *[(data, "invalid_schema", []) for data in INVALID_SCHEMA],
]
ROUTE_CASES: list[tuple[Any, str]] = [
    (None, "missing"),
    (ConnectionError("down"), "unreadable"),
    (b"{", "invalid_json"),
    (doc(hosts="*"), "invalid_schema"),
    (doc() + b" " * 65536, "too_large"),
    (doc(read_pages=False), "off"),
    (doc(hosts=[]), "none"),
]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


GOOD = b'{"colour": "blue"}'
READER_CASES: list[tuple[Any, str]] = [
    (GOOD, "valid"),
    (None, "missing"),
    (ConnectionError("store down"), "unreadable"),
    (b"{not json", "invalid_json"),
    (b"\xff\xfe", "invalid_json"),
    (b'{"colour": "blue", "extra": 1}', "invalid_schema"),
    (b'{"colour": "' + b"b" * 64 + b'"}', "too_large"),
]


class Cache:
    """A ``RuntimeConfigReader`` over a fake object, a fake clock and a schema of its own
    (one key, ``colour``): nothing of web search is involved. Built INSIDE each test, so a
    missing module is a FAILED test, not a setup error."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = importlib.import_module("audittrace.services.runtime_config.store")
        reader = importlib.import_module("audittrace.services.runtime_config.reader")
        schema = importlib.import_module("audittrace.services.runtime_config.schema")
        errors = importlib.import_module("audittrace.services.runtime_config.errors")
        self.obj = FakePolicyObject(GOOD)
        self.test_clock = Clock()
        monkeypatch.setattr(store, "stat_object", self.obj.stat_object)
        monkeypatch.setattr(store, "read_object", self.obj.read_object)
        monkeypatch.setattr(reader, "clock", self.test_clock)

        class Colour(schema.ConfigSchema):  # type: ignore[misc, name-defined]
            def parse(self, document: Any) -> str:
                if not isinstance(document, dict) or set(document) != {"colour"}:
                    raise errors.SchemaError("colour")
                return str(document["colour"])

        self.reader = reader.RuntimeConfigReader(
            "policy/test/colour.json",
            Colour(),
            max_bytes=64,
            refresh_s=60,
            max_stale_s=300,
        )

    async def current(self) -> Any:
        return await self.reader.current()


class TestTheDocument:
    def test_the_outcomes_are_a_closed_set_and_the_caps_are_stated(self) -> None:
        policy = importlib.import_module("audittrace.services.web_search.policy")
        assert set(policy.OUTCOMES) == OUTCOMES
        assert (policy.MAX_BYTES, policy.MAX_HOSTS, policy.SCHEMA) == (65536, 500, 1)
        assert (policy.BUCKET_KEY, policy.REFRESH_S, policy.MAX_STALE_S) == (
            "policy/web-search/read-policy.json",
            60,
            300,
        )
        reader = policy.READER
        assert type(reader).__name__ == "RuntimeConfigReader"
        assert (reader.key, reader.max_bytes, reader.refresh_s, reader.max_stale_s) == (
            policy.BUCKET_KEY,
            65536,
            60,
            300,
        )

    @pytest.mark.parametrize(
        ("data", "outcome", "hosts"),
        DOCUMENT_CASES,
        ids=[f"{n}-{case[1]}" for n, case in enumerate(DOCUMENT_CASES)],
    )
    def test_every_document_has_exactly_one_outcome(
        self, data: bytes, outcome: str, hosts: list[str]
    ) -> None:
        policy = importlib.import_module("audittrace.services.web_search.policy")
        parsed = policy.parse_policy(data, etag='"e1"')
        assert (parsed.outcome, sorted(parsed.hosts)) == (outcome, hosts)
        assert (parsed.sha256, parsed.etag) == (sha256(data), '"e1"')
        assert parsed.reads_pages is (outcome in READS_PAGES)

    def test_a_host_is_allowed_only_by_an_exact_name_or_by_the_marker(self) -> None:
        policy = importlib.import_module("audittrace.services.web_search.policy")
        listed = policy.parse_policy(doc(), etag=None)
        assert [
            listed.allows(h)
            for h in (
                "pages.example",
                "www.pages.example",
                "pages.example.evil.test",
                "example",
            )
        ] == [True, False, False, False]
        assert (
            policy.parse_policy(doc(hosts=["*"]), etag=None).allows("anything.example")
            is True
        )
        for refusing in (doc(hosts=[]), doc(read_pages=False), b"{", doc(schema=9)):
            assert (
                policy.parse_policy(refusing, etag=None).allows("pages.example")
                is False
            )


class TestTheSharedReader:
    def test_the_generic_outcomes_are_a_closed_set(self) -> None:
        outcomes = importlib.import_module(
            "audittrace.services.runtime_config.outcomes"
        )
        assert set(outcomes.OUTCOMES) == GENERIC_OUTCOMES

    @pytest.mark.parametrize(
        ("data", "outcome"),
        READER_CASES,
        ids=[f"{n}-{outcome}" for n, (_data, outcome) in enumerate(READER_CASES)],
    )
    async def test_every_object_state_has_exactly_one_outcome_and_only_valid_carries_a_value(
        self, monkeypatch: pytest.MonkeyPatch, data: Any, outcome: str
    ) -> None:
        cache = Cache(monkeypatch)
        cache.obj.data = data
        snapshot = await cache.current()
        assert snapshot.outcome == outcome
        assert snapshot.value == ("blue" if outcome == "valid" else None)
        # the hash names the bytes that were read in full; an object over the cap is not read in full
        fully_read = isinstance(data, bytes) and outcome != "too_large"
        assert snapshot.sha256 == (sha256(data) if fully_read else None)
        assert snapshot.etag == (
            cache.obj.stat_policy() if isinstance(data, bytes) else None
        )
        assert cache.obj.keys and set(cache.obj.keys) == {"policy/test/colour.json"}

    async def test_the_store_is_asked_at_most_once_per_refresh_period(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        for _ in range(5):
            assert (await cache.current()).outcome == "valid"
        assert (cache.obj.stats, cache.obj.reads) == (1, 1)
        cache.test_clock.now += 59.9
        await cache.current()
        assert (cache.obj.stats, cache.obj.reads) == (1, 1)

    async def test_an_unchanged_etag_is_not_read_again_and_a_changed_one_applies_without_a_restart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        await cache.current()
        cache.test_clock.now += 60
        await cache.current()
        assert (cache.obj.stats, cache.obj.reads) == (2, 1)
        changed_bytes = b'{"colour": "red"}'
        cache.obj.data = changed_bytes
        cache.test_clock.now += 60
        changed = await cache.current()
        assert (changed.value, changed.sha256, changed.etag, cache.obj.reads) == (
            "red",
            sha256(changed_bytes),
            cache.obj.stat_policy(),
            2,
        )

    async def test_a_cached_value_is_never_served_beyond_the_max_stale_age(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        assert (await cache.current()).outcome == "valid"
        cache.obj.data = ConnectionError("store down")
        cache.test_clock.now += 299.9
        kept = await cache.current()
        assert (kept.outcome, kept.value) == (
            "valid",
            "blue",
        )  # the last good check is under 300 s old
        cache.test_clock.now += 0.2
        stale = await cache.current()
        assert (stale.outcome, stale.value) == ("stale", None)
        cache.obj.data = GOOD
        cache.test_clock.now += 60
        assert (await cache.current()).outcome == "valid"

    async def test_a_deleted_or_broken_object_applies_at_the_next_refresh_not_at_the_stale_age(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = Cache(monkeypatch)
        assert (await cache.current()).outcome == "valid"
        for data, outcome in ((None, "missing"), (b"{", "invalid_json")):
            cache.obj.data = data
            cache.test_clock.now += 60
            snapshot = await cache.current()
            assert (snapshot.outcome, snapshot.value) == (outcome, None)

    def test_one_class_per_file_and_the_reader_holds_no_write(self) -> None:
        """The READ path holds no write: ``reader.py`` calls the store only through
        ``store.stat_object`` and ``store.read_object``; the bounded read asks for
        ``max_bytes + 1`` so "too large" is seen without reading the object."""
        files = [f for f in _all_new_modules() if f.parent == SHARED]
        assert {f.name for f in files} >= {
            "reader.py",
            "store.py",
            "schema.py",
            "snapshot.py",
            "outcomes.py",
            "errors.py",
        }
        for path in files:
            tree = ast.parse(path.read_text())
            assert len([n for n in tree.body if isinstance(n, ast.ClassDef)]) <= 1, (
                path.name
            )
            assert not [
                n for n in ast.walk(tree) if isinstance(n, ast.Try) and n.finalbody
            ], f"{path.name}: use a context manager"
        tree = ast.parse((SHARED / "reader.py").read_text())
        used = {
            ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)
        } | {
            ast.unparse(n.args[0])
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and ast.unparse(n.func) == "asyncio.to_thread"
            and n.args
        }
        assert {
            "store.stat_object",
            "store.read_object",
        } <= used and "store.write_object" not in used
        store_tree = ast.parse((SHARED / "store.py").read_text())
        reads = [
            ast.unparse(n)
            for n in ast.walk(store_tree)
            if isinstance(n, ast.Call) and ast.unparse(n.func).endswith(".read")
        ]
        assert reads and all("max_bytes + 1" in r for r in reads), reads
        assert "web_search" not in "".join(f.read_text() for f in files), (
            "the shared reader knows nothing of its callers"
        )


class TestThePolicyOverTheReader:
    async def test_a_cached_all_is_never_served_beyond_the_max_stale_age(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        policy = importlib.import_module("audittrace.services.web_search.policy")
        reader = importlib.import_module("audittrace.services.runtime_config.reader")
        clock = Clock()
        with world(monkeypatch, hosts=("*",)) as web:
            monkeypatch.setattr(reader, "clock", clock)
            policy.READER.reset()
            assert (
                (await policy.current()).outcome,
                (await policy.current()).reads_pages,
            ) == ("all", True)
            web.policy.data = ConnectionError("store down")
            clock.now += 300.1
            stale = await policy.current()
            assert (
                stale.outcome,
                stale.reads_pages,
                stale.allows("pages.example"),
            ) == ("stale", False, False)
            assert web.policy.keys and set(web.policy.keys) == {policy.BUCKET_KEY}


class TestTheRoute:
    @pytest.mark.parametrize(
        ("policy", "outcome"),
        ROUTE_CASES,
        ids=[outcome for _policy, outcome in ROUTE_CASES],
    )
    async def test_without_a_reading_policy_the_search_answers_snippets_only(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, policy: Any, outcome: str
    ) -> None:
        with world(monkeypatch, policy=policy) as web:
            response = post_search(client)
            assert web.page_requests() == [] and web.dialled == []
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["pages"] == [] and len(body["results"]) == 1
        (row,) = await all_rows()
        record = json.loads(row.web_search)
        assert record["policy"]["outcome"] == outcome and record["pages"] == []
        assert "Visite des terrasses" not in row.answer

    async def test_listed_reads_the_listed_host_and_refuses_the_other_without_a_request(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(
            monkeypatch, "http://pages.example/lavaux", "http://other.example/x"
        ) as web:
            response = post_search(client)
            assert [r["host"] for r in web.page_requests()] == ["pages.example"]
        fetches = {p["url"]: p["fetch"] for p in response.json()["pages"]}
        assert fetches == {
            "http://pages.example/lavaux": "fetched",
            "http://other.example/x": "refused_host",
        }

    async def test_all_reads_a_public_host_and_still_refuses_a_private_address(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        urls = ("http://pages.example/lavaux", "http://intranet.example/x")
        with world(
            monkeypatch,
            *urls,
            hosts=("*",),
            addresses={"intranet.example": ["10.0.0.9"]},
        ) as web:
            response = post_search(client)
            assert [r["host"] for r in web.page_requests()] == ["pages.example"]
            assert web.dialled == [(PUBLIC_V4, 80)]
        assert [p["fetch"] for p in response.json()["pages"]] == [
            "fetched",
            "refused_address",
        ]

    async def test_the_row_names_the_policy_that_applied_inside_the_content_hash(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data = policy_bytes(("pages.example",))
        with world(monkeypatch, policy=data) as web:
            assert post_search(client).status_code == 200
            etag = web.policy.stat_policy()
        (row,) = await all_rows()
        record = json.loads(row.web_search)
        assert record["policy"] == {
            "outcome": "listed",
            "sha256": sha256(data),
            "etag": etag,
        }
        assert verify_content_hash(row) is True
        row.web_search = row.web_search.replace(sha256(data), sha256(b"another policy"))
        assert verify_content_hash(row) is False

    async def test_a_changed_policy_applies_to_the_next_search_after_the_refresh_period(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        policy = importlib.import_module("audittrace.services.web_search.policy")
        reader = importlib.import_module("audittrace.services.runtime_config.reader")
        clock = Clock()
        with world(monkeypatch) as web:
            monkeypatch.setattr(reader, "clock", clock)
            policy.READER.reset()
            assert len(post_search(client).json()["pages"]) == 1
            web.policy.data = doc(read_pages=False)
            assert (
                len(post_search(client).json()["pages"]) == 1
            )  # inside the 60 s period
            clock.now += 60
            assert post_search(client).json()["pages"] == []


class TestTheWritePath:
    def put(
        self,
        client: Any,
        body: Any,
        *,
        sub: str = ADMIN,
        scope: str = "audittrace:admin",
    ) -> Any:
        with identity(sub, scope):
            return client.put(POLICY_PATH, json=body, headers=bearer(sub))

    async def test_an_operator_write_is_validated_stored_and_recorded_with_old_and_new(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        new = {"schema": 1, "read_pages": True, "hosts": ["*"]}
        with world(monkeypatch) as web:
            store = importlib.import_module("audittrace.services.runtime_config.store")
            written: list[bytes] = []
            monkeypatch.setattr(
                store,
                "write_object",
                lambda key, data: written.append(data) or '"new-etag"',
            )
            old_sha = sha256(web.policy.data)
            response = self.put(client, new)
        assert response.status_code == 200, response.text
        (data,) = written
        assert json.loads(data) == new
        assert response.json() == {
            "outcome": "all",
            "sha256": sha256(data),
            "etag": '"new-etag"',
            "previous_sha256": old_sha,
        }
        (row,) = await all_rows()
        assert (row.event_class, row.status, row.user_id) == (
            "policy_change",
            "success",
            ADMIN,
        )
        record = json.loads(row.web_search)
        assert record == {
            "version": 1,
            "kind": "policy_change",
            "old": {"outcome": "listed", "sha256": old_sha},
            "new": {"outcome": "all", "sha256": sha256(data), "etag": '"new-etag"'},
            "document": new,
        }
        assert verify_content_hash(row) is True

    @pytest.mark.parametrize(
        "body",
        [
            {"schema": 1, "read_pages": True, "hosts": "*"},
            {"schema": 1, "read_pages": True},
            {"schema": 1, "read_pages": True, "hosts": ["*.example.org"]},
            [],
        ],
        ids=["hosts-not-a-list", "hosts-missing", "wildcard-pattern", "not-an-object"],
    )
    async def test_an_invalid_document_is_exactly_400_stores_nothing_and_leaves_a_failed_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, body: Any
    ) -> None:
        with world(monkeypatch):
            store = importlib.import_module("audittrace.services.runtime_config.store")
            written: list[bytes] = []
            monkeypatch.setattr(
                store, "write_object", lambda key, data: written.append(data) or '"x"'
            )
            response = self.put(client, body)
        assert response.status_code == 400 and written == []
        (row,) = await all_rows()
        assert (row.event_class, row.status, row.failure_class, row.web_search) == (
            "policy_change",
            "failed",
            "web_search_policy_invalid",
            None,
        )

    @pytest.mark.parametrize(
        "scope",
        [
            "audittrace:web_search",
            "audittrace:query",
            AUDIT_SCOPE,
            "memory:episodic:write",
        ],
    )
    async def test_without_the_admin_scope_it_is_exactly_403_and_nothing_is_written(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, scope: str
    ) -> None:
        with world(monkeypatch):
            store = importlib.import_module("audittrace.services.runtime_config.store")
            written: list[bytes] = []
            monkeypatch.setattr(
                store, "write_object", lambda key, data: written.append(data) or '"x"'
            )
            response = self.put(
                client, {"schema": 1, "read_pages": True, "hosts": ["*"]}, scope=scope
            )
        assert response.status_code == 403 and written == [] and await all_rows() == []

    def test_no_token_is_exactly_401(self, client: Any) -> None:
        assert (
            client.put(
                POLICY_PATH, json={"schema": 1, "read_pages": False, "hosts": []}
            ).status_code
            == 401
        )

    def test_the_bff_has_no_route_to_the_policy(self) -> None:
        bff = (Path(audittrace.__file__).parents[2] / "bff" / "app.py").read_text()
        assert "/system" not in bff and "read-policy" not in bff
        assert (ROOT / "policy.py").exists()
