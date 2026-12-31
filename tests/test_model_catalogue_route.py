"""I3 WU-C2: ``GET`` and ``PUT /system/models/catalogue`` (ADDENDUM-2 section 5, ADDENDUM-3
A1 and A2, spec-gate r2 B1: a PUT is in force on its own replica before it answers)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from audittrace.auth import require_user, validate_jwt
from audittrace.identity import UserContext
from audittrace.integrity import verify_content_hash
from audittrace.routes import model_catalogue as route_module
from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.request_limits.policy import POLICY_KEY
from audittrace.services.request_limits.value import DEFAULTS
from audittrace.services.runtime_config import store
from tests._evidence_rig import all_rows, bearer, identity
from tests._model_catalogue_rig import (
    DOC,
    CatalogueObject,
    catalogue_on,
    forget_limits,
    settings_env,
)
from tests._web_search_rig import FakePolicyObject, sha256

PATH = "/system/models/catalogue"
ADMIN = "00000000-0000-4000-8000-0000000000c7"
SCOPE = "audittrace:admin"
NEW = {"version": 1, "models": [{"id": "new-model", "default": True}]}


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def rows() -> list[Any]:
    return asyncio.run(all_rows())


class Writes:
    """The write seam: every stored document, and the row count at the moment of writing."""

    def __init__(self, fake: FakePolicyObject) -> None:
        self.fake = fake
        self.stored: list[bytes] = []
        self.rows_at_write: list[int] = []
        self.fail: BaseException | None = None

    def __call__(self, key: str, data: bytes) -> str:
        assert key == catalogue_module.BUCKET_KEY
        self.rows_at_write.append(rows_count_now())
        if self.fail is not None:
            raise self.fail
        self.stored.append(data)
        self.fake.data = data
        return f'"{sha256(data)[:32]}"'


def rows_count_now() -> int:
    # called from the writer's thread, which has no running loop of its own
    return len(asyncio.run(all_rows()))


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch, app: Any
) -> Iterator[tuple[TestClient, Writes]]:
    with catalogue_on(monkeypatch) as fake, TestClient(app) as client:
        writes = Writes(fake)
        monkeypatch.setattr(store, "write_object", writes)
        yield client, writes


def put(client: TestClient, body: Any, scope: str = SCOPE, **kwargs: Any) -> Any:
    with identity(ADMIN, scope):
        if isinstance(body, bytes):
            return client.put(PATH, content=body, headers=bearer(ADMIN), **kwargs)
        return client.put(PATH, json=body, headers=bearer(ADMIN), **kwargs)


def get(client: TestClient, scope: str = SCOPE) -> Any:
    with identity(ADMIN, scope):
        return client.get(PATH, headers=bearer(ADMIN))


def ids(client: TestClient) -> list[str]:
    return [m["id"] for m in client.get("/v1/models").json()["data"]]


def test_put_writes_row_before_object(world: tuple[TestClient, Writes]) -> None:
    client, writes = world
    response = put(client, NEW)
    assert response.status_code == 200, response.text
    assert writes.rows_at_write == [1]
    assert writes.stored == [canonical(NEW)]
    body = response.json()
    assert body == {
        "sha256": sha256(canonical(NEW)),
        "etag": f'"{sha256(canonical(NEW))[:32]}"',
        "previous_sha256": sha256(DOC),
    }


def test_change_row_old_names_outcome_and_source(
    world: tuple[TestClient, Writes],
) -> None:
    client, _writes = world
    assert put(client, NEW).status_code == 200
    (row,) = rows()
    assert (row.status, row.failure_class, row.event_class, row.source) == (
        "success",
        None,
        "policy_change",
        "admin",
    )
    assert row.question == "model catalogue change"
    assert row.user_id == ADMIN
    assert json.loads(row.answer) == {
        "version": 1,
        "kind": "model_catalogue_change",
        "old": {"outcome": "valid", "sha256": sha256(DOC), "source": "object"},
        "requested": {"sha256": sha256(canonical(NEW))},
        "document": NEW,
    }
    assert row.web_search is None
    assert verify_content_hash(row)


# the audit row names what the STORE holds, not this replica's held state (operator
# 2026-12-30: fresh read on every admin policy PUT)

OTHER = canonical({"version": 1, "models": [{"id": "from-b", "default": True}]})


def previous(response: Any) -> tuple[Any, dict[str, Any]]:
    """``previous_sha256`` of the answer and ``old`` of the one change row."""
    assert response.status_code == 200, response.text
    (row,) = rows()
    return response.json()["previous_sha256"], json.loads(row.answer)["old"]


def test_the_change_row_names_the_document_another_replica_wrote(
    world: tuple[TestClient, Writes],
) -> None:
    client, writes = world
    assert ids(client) == ["qwen", "apertus"]  # this replica holds DOC
    writes.fake.data = OTHER  # written elsewhere, not yet refreshed here
    assert previous(put(client, NEW)) == (
        sha256(OTHER),
        {"outcome": "valid", "sha256": sha256(OTHER), "source": "object"},
    )


def test_the_change_row_says_unreadable_when_the_store_does_not_answer(
    world: tuple[TestClient, Writes],
) -> None:
    client, writes = world
    assert ids(client) == ["qwen", "apertus"]  # a document is held
    writes.fake.data = ConnectionError("down")
    assert previous(put(client, NEW)) == (
        None,
        {"outcome": "unreadable", "sha256": None, "source": "none"},
    )


def test_the_change_row_says_missing_and_seed_when_the_object_was_deleted(
    world: tuple[TestClient, Writes],
) -> None:
    client, writes = world
    assert ids(client) == ["qwen", "apertus"]
    writes.fake.data = None
    assert previous(put(client, NEW)) == (
        None,
        {"outcome": "missing", "sha256": None, "source": "seed"},
    )


@pytest.mark.parametrize(
    "body",
    [
        {"version": 1, "models": []},
        {
            "version": 1,
            "models": [{"id": "a", "default": True}, {"id": "b", "default": True}],
        },
        {
            "version": 1,
            "models": [
                {"id": "a", "default": True, "tool_call_dialect": "apertus-native-v9"}
            ],
        },
        b"{not json",
        b"[" * 60000,
        b" " * 65537,
        b'{"version": 1, "models": [{"id": "a", "default": true}], "x": "'
        + b"y" * 66000
        + b'"}',
        b"null",
    ],
    ids=[
        "empty",
        "two-defaults",
        "unknown-dialect",
        "not-json",
        "deep",
        "oversize-blank",
        "oversize",
        "null",
    ],
)
def test_put_invalid_is_400_failed_row_nothing_stored(
    world: tuple[TestClient, Writes], body: Any
) -> None:
    client, writes = world
    response = put(client, body)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert (error["code"], error["type"], error["status"]) == (
        "model_catalogue_invalid",
        "invalid_request_error",
        400,
    )
    assert writes.stored == []
    (row,) = rows()
    assert (row.status, row.failure_class, row.event_class) == (
        "failed",
        "model_catalogue_invalid",
        "policy_change",
    )
    assert get(client).json()["sha256"] == sha256(DOC)


def test_put_with_upstream_is_400_not_supported(
    world: tuple[TestClient, Writes],
) -> None:
    client, writes = world
    body = {
        "version": 1,
        "models": [
            {"id": "a", "default": True, "upstream": {"base_url": "http://x/v1"}}
        ],
    }
    response = put(client, body)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "model_upstream_not_supported"
    assert "upstream" in error["message"] and "not supported" in error["message"]
    assert writes.stored == []
    (row,) = rows()
    assert (row.status, row.failure_class) == ("failed", "model_upstream_not_supported")


def test_put_without_admin_is_403_exactly(world: tuple[TestClient, Writes]) -> None:
    client, writes = world
    response = put(client, NEW, scope="audittrace:query audittrace:audit")
    assert response.status_code == 403
    assert writes.stored == [] and rows() == []
    after = get(client)
    assert after.status_code == 200
    assert after.json()["sha256"] == sha256(DOC)
    assert [m["id"] for m in after.json()["document"]["models"]] == [
        "apertus",
        "off-model",
        "qwen",
    ]
    assert get(client, scope="audittrace:query").status_code == 403


def test_an_identity_without_the_admin_scope_is_403_behind_the_scope_dependency(
    world: tuple[TestClient, Writes], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, writes = world
    overrides = client.app.dependency_overrides  # type: ignore[attr-defined]
    monkeypatch.setitem(overrides, validate_jwt, lambda: {"sub": ADMIN})
    monkeypatch.setitem(
        overrides,
        require_user,
        lambda: UserContext(
            user_id=ADMIN,
            username="x",
            agent_type="test",
            scopes=("audittrace:query",),
            is_admin=False,
        ),
    )
    for response in (
        client.put(PATH, json=NEW, headers=bearer(ADMIN)),
        client.get(PATH, headers=bearer(ADMIN)),
    ):
        assert response.status_code == 403
        assert response.json()["detail"] == "Required scope: audittrace:admin"
    assert writes.stored == [] and rows() == []


def test_put_without_bearer_is_401(world: tuple[TestClient, Writes]) -> None:
    client, writes = world
    for response in (client.put(PATH, json=NEW), client.get(PATH)):
        assert response.status_code == 401
    assert writes.stored == [] and rows() == []


def test_row_not_stored_is_503_nothing_applied(
    world: tuple[TestClient, Writes], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, writes = world
    real = route_module._persist_interaction
    calls: list[dict[str, Any]] = []

    async def first_fails(*args: Any, **kwargs: Any) -> int | None:
        calls.append(kwargs)
        return None if len(calls) == 1 else await real(*args, **kwargs)

    monkeypatch.setattr(route_module, "_persist_interaction", first_fails)
    response = put(client, NEW)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "model_catalogue_not_recorded"
    assert writes.stored == []
    (row,) = rows()
    assert (row.status, row.failure_class) == ("failed", "model_catalogue_not_recorded")
    assert ids(client) == ["qwen", "apertus"]


def test_store_failure_after_the_row_is_503_store_failed(
    world: tuple[TestClient, Writes], caplog: pytest.LogCaptureFixture
) -> None:
    client, writes = world
    writes.fail = ConnectionError("secret-bearing detail")
    with caplog.at_level("ERROR", logger=route_module.__name__):
        response = put(client, NEW)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "model_catalogue_store_failed"
    assert "secret-bearing detail" not in response.text
    assert [r.failure_class for r in rows()] == [None, "model_catalogue_store_failed"]
    assert any(r.exc_info for r in caplog.records if r.name == route_module.__name__)
    assert ids(client) == ["qwen", "apertus"]


def test_get_names_source_seed_then_object(
    monkeypatch: pytest.MonkeyPatch, app: Any
) -> None:
    with catalogue_on(monkeypatch, None) as fake, TestClient(app) as client:
        monkeypatch.setattr(store, "write_object", Writes(fake))
        before = get(client)
        assert before.status_code == 200
        assert before.json() == {
            "document": {
                "version": 1,
                "models": [{"id": "seeded", "enabled": True, "default": True}],
            },
            "sha256": None,
            "outcome": "missing",
            "source": "seed",
        }
        assert put(client, NEW).status_code == 200
        after = get(client).json()
    assert (after["source"], after["outcome"], after["sha256"]) == (
        "object",
        "valid",
        sha256(canonical(NEW)),
    )


def test_get_is_200_with_outcome_when_unavailable(
    monkeypatch: pytest.MonkeyPatch, app: Any
) -> None:
    with catalogue_on(monkeypatch, b"{"), TestClient(app) as client:
        response = get(client)
    assert response.status_code == 200
    assert response.json() == {
        "document": None,
        "sha256": sha256(b"{"),
        "outcome": "invalid_json",
        "source": "none",
    }


def test_put_works_while_unavailable(monkeypatch: pytest.MonkeyPatch, app: Any) -> None:
    with catalogue_on(monkeypatch, b"{") as fake, TestClient(app) as client:
        monkeypatch.setattr(store, "write_object", Writes(fake))
        assert client.get("/v1/models").status_code == 503
        response = put(client, NEW)
        assert response.status_code == 200
        assert response.json()["previous_sha256"] == sha256(b"{")
        assert ids(client) == ["new-model"]


def test_a_put_after_a_stale_outage_is_served_at_once(
    world: tuple[TestClient, Writes], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, writes = world
    passed = [0.0]
    monkeypatch.setattr(catalogue_module, "clock", lambda: time.monotonic() + passed[0])
    assert ids(client) == ["qwen", "apertus"]
    writes.fake.data = ConnectionError("down")
    client.portal.call(catalogue_module.CATALOGUE.check)  # type: ignore[union-attr]
    passed[0] = DEFAULTS.model_catalogue_max_stale_seconds + 1
    assert client.get("/v1/models").status_code == 503
    assert put(client, NEW).status_code == 200
    assert ids(client) == ["new-model"]  # no check has run since the outage


def test_put_resets_reader(
    world: tuple[TestClient, Writes], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _writes = world
    calls: list[int] = []
    reader = catalogue_module.CATALOGUE.reader
    real = reader.reset
    monkeypatch.setattr(reader, "reset", lambda: (calls.append(1), real())[1])
    assert put(client, NEW).status_code == 200
    assert calls == [1]


def test_put_is_visible_to_next_request_same_process(
    world: tuple[TestClient, Writes],
) -> None:
    client, _writes = world
    assert ids(client) == ["qwen", "apertus"]  # held, and the refresh is 60 s away
    assert put(client, NEW).status_code == 200
    assert ids(client) == ["new-model"]


async def test_a_check_begun_before_a_write_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stale read of an in-flight check never overwrites the written document."""
    entered, release = threading.Event(), threading.Event()
    fake = FakePolicyObject(DOC)

    def slow_stat(key: str) -> str | None:
        etag = fake.stat_object(key)
        entered.set()
        assert release.wait(30)
        return etag

    monkeypatch.setattr(store, "stat_object", slow_stat)
    monkeypatch.setattr(store, "read_object", fake.read_object)
    built = catalogue_module.new_catalogue(lambda: None)
    running = asyncio.create_task(built.check())
    assert await asyncio.to_thread(entered.wait, 30)
    written = catalogue_module.SCHEMA.parse(NEW)
    built.apply_written(written, "written-sha")
    release.set()
    await running
    state = await built.view()
    assert (state.sha256, state.catalogue) == ("written-sha", written)


@pytest.mark.parametrize(
    ("stored", "old"),
    [
        (DOC, {"outcome": "valid", "sha256": sha256(DOC), "source": "object"}),
        (None, {"outcome": "missing", "sha256": None, "source": "none"}),
    ],
    ids=["a-document-is-stored", "nothing-stored"],
)
def test_switched_off_the_admin_get_reads_nothing_and_a_put_names_what_it_replaces(
    stored: bytes | None,
    old: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    app: Any,
) -> None:
    fake = CatalogueObject(stored)
    reads: list[str] = []

    def counted(key: str) -> str | None:
        reads.append(key)
        return fake.stat_object(key)

    monkeypatch.setattr(store, "stat_object", counted)
    monkeypatch.setattr(store, "read_object", fake.read_object)
    writes = Writes(fake)
    monkeypatch.setattr(store, "write_object", writes)
    catalogue_module.CATALOGUE.reset()
    forget_limits()  # this process has read no limits: the PUT below must ask
    with (
        settings_env(
            monkeypatch,
            AUDITTRACE_MODEL_CATALOGUE_ENABLED="false",
            # a seed set by hand: switched off, it stands in for nothing
            AUDITTRACE_MODEL_CATALOGUE_SEED='["seeded"]',
        ),
        TestClient(app) as client,
    ):
        assert get(client).json() == {
            "document": None,
            "sha256": None,
            "outcome": "off",
            "source": "none",
        }
        assert reads == []  # GET while off reads nothing
        assert previous(put(client, NEW)) == (old["sha256"], old)
    # the PUT asks for its size cap, then for the document it replaces
    assert reads == [POLICY_KEY, catalogue_module.BUCKET_KEY]
    assert writes.stored == [canonical(NEW)]
    catalogue_module.CATALOGUE.reset()
    forget_limits()


def _wide_document() -> dict[str, Any]:
    """Valid by every schema rule; non-ASCII ids and labels."""
    return {
        "version": 1,
        "models": [
            {
                "id": f"{index:02d}" + "é" * 198,
                "label": "é" * 200,
                "default": index == 0,
            }
            for index in range(64)
        ],
    }


@pytest.mark.parametrize("shape", ["padded", "canonical-grows"])
def test_a_valid_document_over_the_size_limit_is_400(
    world: tuple[TestClient, Writes], shape: str
) -> None:
    client, writes = world
    if shape == "padded":
        body = canonical(NEW) + b" " * DEFAULTS.model_catalogue_max_bytes
    else:
        document = _wide_document()
        body = json.dumps(document, ensure_ascii=False).encode()
        assert len(body) < DEFAULTS.model_catalogue_max_bytes < len(canonical(document))
        catalogue_module.SCHEMA.parse(document)  # the size is its only fault
    response = put(client, body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "model_catalogue_invalid"
    assert writes.stored == []
    (row,) = rows()
    assert row.failure_class == "model_catalogue_invalid"


def test_a_put_with_a_dialect_is_stored_and_answered_by_get(
    world: tuple[TestClient, Writes],
) -> None:
    client, writes = world
    body = {
        "version": 1,
        "models": [
            {"id": "a", "default": True, "tool_call_dialect": "apertus-native-v1"},
            {"id": "b"},
        ],
    }
    assert put(client, body).status_code == 200
    assert writes.stored == [canonical(body)]
    got = get(client).json()["document"]["models"]
    assert [m.get("tool_call_dialect") for m in got] == ["apertus-native-v1", None]
    assert "tool_call_dialect" not in got[1]
