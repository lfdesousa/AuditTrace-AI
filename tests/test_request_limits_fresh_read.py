"""IR-1 operator decision of 2026-12-30 (N1): ``PUT /system/request-limits/policy`` reads the
stored policy from the store before it names what it replaces, not from this replica's cache.

The reader's clock does not move here, so its cache stays fresh throughout.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import Any

import pytest

from audittrace.routes import request_limits_policy as route
from audittrace.services.request_limits import policy
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import USER
from tests.test_request_limits_policy import (  # noqa: F401 - store is a fixture
    DOCUMENT,
    ROUTE,
    Store,
    store,
)


@pytest.fixture(autouse=True)
def _nothing_held() -> Iterator[None]:
    policy.READER.reset()
    policy.HELD.reset()
    yield
    policy.READER.reset()
    policy.HELD.reset()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    records: list[Any] = []

    async def persist(*args: Any, **kwargs: Any) -> int | None:
        records.append(json.loads(kwargs["web_search"]))
        return 1

    monkeypatch.setattr(route, "_persist_interaction", persist)
    return records


def _put(client: Any, **over: int) -> Any:
    return client.put(ROUTE, json={**DOCUMENT, **over}, headers=bearer(USER))


def test_the_put_names_what_another_replica_stored(
    client: Any,
    store: Store,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    rows: list[Any],
) -> None:
    """Breaks if the previous hash and the row's ``old`` come from this replica's cache."""
    monkeypatch.setattr(
        route.store, "write_object", lambda key, data: store.put(data) or "etag"
    )
    with identity(USER, "audittrace:admin"):
        assert client.get(ROUTE, headers=bearer(USER)).json()["outcome"] == "missing"
        store.put(image_max_files=7)  # another replica took a write
        theirs = hashlib.sha256(store.data or b"").hexdigest()
        answer = _put(client, image_max_files=3)
    assert answer.json()["previous_sha256"] == theirs, answer.text
    assert rows[0]["old"] == {"outcome": "valid", "sha256": theirs}


def test_a_put_that_cannot_read_the_store_does_not_name_the_cached_hash(
    client: Any,
    store: Store,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    rows: list[Any],
) -> None:
    """What was there is then unknown; the limits in force do not move."""
    monkeypatch.setattr(route.store, "write_object", lambda key, data: "etag")
    store.put(image_max_files=7)
    with identity(USER, "audittrace:admin"):
        assert client.get(ROUTE, headers=bearer(USER)).json()["outcome"] == "valid"
        store.down = True
        answer = _put(client, image_max_files=3)
    assert answer.status_code == 200, answer.text
    assert answer.json()["previous_sha256"] is None
    assert rows[0]["old"] == {"outcome": "unreadable", "sha256": None}
    assert policy.HELD.limits().image_max_files == 7
