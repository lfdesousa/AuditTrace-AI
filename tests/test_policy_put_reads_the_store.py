"""IR-1 operator decision of 2026-12-30: every admin policy PUT reads the stored policy from
the store before it names what it replaces, never from this replica's cache; and it resets
its reader AFTER the write, so a read made while the write is under way is not kept.

The reader's clock is frozen, so its cache stays fresh throughout. The store is one object
in memory, standing for the shared bucket that every replica reads.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
from collections.abc import Iterator
from typing import Any

import pytest

from audittrace.routes import (
    image_ingest_policy,
    request_limits_policy,
    web_search_policy,
)
from audittrace.services import image_ingest, request_limits, web_search
from audittrace.services.runtime_config import reader as reader_module
from audittrace.services.runtime_config import store
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import USER
from tests.test_request_limits_policy import DOCUMENT


@dataclasses.dataclass(frozen=True)
class Kind:
    """One admin policy: its route, its modules and two valid documents."""

    url: str
    route: Any
    policy: Any
    first: dict[str, Any]
    second: dict[str, Any]
    outcome: str


_IMAGE = {
    "version": 1,
    "enabled": True,
    "accepted_formats": ["jpeg"],
    "keep_original": False,
    "corpus_max_items": 10,
    "private_max_items_per_owner": 10,
}
_WEB = {"schema": 1, "read_pages": True, "hosts": ["*"]}

KINDS = {
    "image_ingest": Kind(
        "/system/image-ingest/policy",
        image_ingest_policy,
        image_ingest.policy,
        _IMAGE,
        {**_IMAGE, "corpus_max_items": 7},
        "valid",
    ),
    "web_search": Kind(
        "/system/web-search/read-policy",
        web_search_policy,
        web_search.policy,
        _WEB,
        {**_WEB, "hosts": ["example.org"]},
        "all",
    ),
    "request_limits": Kind(
        "/system/request-limits/policy",
        request_limits_policy,
        request_limits.policy,
        DOCUMENT,
        {**DOCUMENT, "image_max_files": 7},
        "valid",
    ),
}
# request limits has its own cases in test_request_limits_fresh_read.py
READ_CASES = pytest.mark.parametrize("name", ["image_ingest", "web_search"])


def _bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _sha(document: dict[str, Any]) -> str:
    return hashlib.sha256(_bytes(document)).hexdigest()


class Bucket:
    def __init__(self) -> None:
        self.data: bytes | None = None
        self.down = False

    def stat(self, _key: str) -> str | None:
        if self.down:
            raise ConnectionError("store down")
        return None if self.data is None else hashlib.sha256(self.data).hexdigest()

    def read(self, _key: str, _max_bytes: int) -> bytes:
        assert self.data is not None
        return self.data


@pytest.fixture(autouse=True)
def _nothing_held() -> Iterator[None]:
    def forget() -> None:
        for kind in KINDS.values():
            kind.policy.READER.reset()
        request_limits.policy.HELD.reset()

    forget()
    yield
    forget()


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Bucket:
    held = Bucket()
    monkeypatch.setattr(store, "stat_object", held.stat)
    monkeypatch.setattr(store, "read_object", held.read)
    monkeypatch.setattr(reader_module, "clock", lambda: 1000.0)

    def write(_key: str, data: bytes) -> str:
        held.data = data
        return "etag"

    monkeypatch.setattr(store, "write_object", write)
    return held


def _rows(monkeypatch: pytest.MonkeyPatch, kind: Kind) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    async def persist(*_args: Any, **kwargs: Any) -> int | None:
        records.append(json.loads(kwargs["web_search"]))
        return 1

    monkeypatch.setattr(kind.route, "_persist_interaction", persist)
    return records


def _put(client: Any, kind: Kind, document: dict[str, Any]) -> Any:
    with identity(USER, "audittrace:admin"):
        answer = client.put(kind.url, json=document, headers=bearer(USER))
    assert answer.status_code in {200, 503}, answer.text
    return answer


def _cache(kind: Kind) -> Any:
    """This replica reads the policy, and keeps what it read."""
    return asyncio.run(kind.policy.current())


@READ_CASES
def test_the_put_names_what_another_replica_stored(
    name: str, client: Any, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if the previous hash and the row's ``old`` come from this replica's cache."""
    kind, rows = KINDS[name], _rows(monkeypatch, KINDS[name])
    assert _cache(kind).sha256 is None  # nothing stored yet
    bucket.data = _bytes(kind.first)  # another replica took a write
    answer = _put(client, kind, kind.second)
    assert answer.json()["previous_sha256"] == _sha(kind.first)
    assert rows[0]["old"] == {"outcome": kind.outcome, "sha256": _sha(kind.first)}


@READ_CASES
def test_the_put_names_nothing_when_another_replica_removed_the_policy(
    name: str, client: Any, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other direction: the cache holds a policy the store no longer has."""
    kind, rows = KINDS[name], _rows(monkeypatch, KINDS[name])
    bucket.data = _bytes(kind.first)
    assert _cache(kind).sha256 == _sha(kind.first)
    bucket.data = None
    answer = _put(client, kind, kind.second)
    assert answer.json()["previous_sha256"] is None
    assert rows[0]["old"] == {"outcome": "missing", "sha256": None}


@READ_CASES
def test_a_put_that_cannot_read_the_store_never_names_the_cached_hash(
    name: str, client: Any, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if the cached copy of a failed read is recorded as what was there."""
    kind, rows = KINDS[name], _rows(monkeypatch, KINDS[name])
    bucket.data = _bytes(kind.first)
    assert _cache(kind).sha256 == _sha(kind.first)
    bucket.down = True
    answer = _put(client, kind, kind.second)
    assert answer.json()["previous_sha256"] is None
    assert rows[0]["old"] == {"outcome": "unreadable", "sha256": None}
    assert _sha(kind.first) not in answer.text + json.dumps(rows)


@pytest.mark.parametrize("confirmed", [True, False], ids=["stored", "unconfirmed"])
@pytest.mark.parametrize("name", sorted(KINDS))
def test_a_read_made_during_the_write_is_not_kept(
    name: str,
    confirmed: bool,
    client: Any,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the reader is reset before the write instead of after it: the read below
    would cache the old policy for a whole refresh period."""
    kind, _ = KINDS[name], _rows(monkeypatch, KINDS[name])
    bucket.data = _bytes(kind.first)

    def write(_key: str, data: bytes) -> str:
        _cache(kind)  # another request of this replica, while the write is under way
        bucket.data = data
        if not confirmed:
            raise ConnectionError("no answer")
        return "etag"

    monkeypatch.setattr(store, "write_object", write)
    answer = _put(client, kind, kind.second)
    assert answer.status_code == (200 if confirmed else 503), answer.text
    assert _cache(kind).sha256 == _sha(kind.second)
