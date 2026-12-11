"""Tier decision of ``POST /memory/index`` (WU-C1 of the webui corpus curator).

Complements ``test_corpus_publish_contract.py`` (the contract) with the guards
each carries its own neuter:

* the source of a publish is the caller's OWN private object, read from the
  private bucket (neuter: derive the bucket from the target tier -> the read
  goes to the shared bucket);
* a key that is not the caller's own, a quarantine key, a bulk rebuild and an
  unknown value are refused with 400 and nothing is read or written;
* a refused publish (403) is audited ``outcome=failed``; an accepted one carries
  the tier and the source key (neuter: skip the audit call -> no row);
* the pure decision of :func:`resolve_index_tiers`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from audittrace.config import get_settings as real_get_settings
from audittrace.routes.memory import MemoryLayer
from audittrace.routes.memory_index_tiers import (
    IndexTiers,
    resolve_index_tiers,
)

SUB = "curator-sub"
OWN_KEY = f"{SUB}/episodic/programme-note.md"
BEARER = {"Authorization": "Bearer fake-token"}
PUBLISH = {"file": OWN_KEY, "collections": "decisions", "promote": "corpus"}


@dataclass
class Harness:
    collection: AsyncMock
    minio: MagicMock
    audit_index: AsyncMock
    audit_refusal: AsyncMock


@pytest.fixture(autouse=True)
def _mock_nomic_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "audittrace.routes.memory.embed_via_nomic",
        AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]),
    )


@contextmanager
def _caller(scope: str) -> Iterator[Harness]:
    """A JWT caller ``SUB`` with *scope*; storage, ChromaDB and both audit seams mocked."""
    body = MagicMock()
    body.read.return_value = b"# Programme note\n\nShared text for every user.\n"
    body.__enter__.return_value = body
    minio = MagicMock()
    minio.get_object.return_value = body
    collection = AsyncMock()
    collection.get = AsyncMock(return_value={"ids": [], "metadatas": []})
    chroma = MagicMock()
    chroma.get_or_create_collection = AsyncMock(return_value=collection)
    chroma.list_collections = AsyncMock(return_value=[])
    audit_index = AsyncMock()
    audit_refusal = AsyncMock()
    with (
        patch("audittrace.auth.get_settings") as settings,
        patch("audittrace.auth._get_jwks_keys", return_value=["fake-key"]),
        patch(
            "audittrace.auth._decode_jwt_with_allowed_issuers",
            return_value={"sub": SUB, "scope": scope},
        ),
        patch("audittrace.routes.memory._get_minio_client", return_value=minio),
        patch("audittrace.routes.memory.get_chromadb", return_value=chroma),
        patch("audittrace.routes.memory.emit_write_audit", audit_index),
        patch("audittrace.routes.memory_index_tiers.emit_write_audit", audit_refusal),
    ):
        settings.return_value = MagicMock(auth_enabled=True, auth_required=True)
        yield Harness(collection, minio, audit_index, audit_refusal)


class TestPublishSource:
    def test_publish_reads_the_private_bucket(self, client: TestClient) -> None:
        """Neuter: select the bucket from the TARGET tier -> the read hits the shared bucket."""
        with _caller("memory:episodic:write memory:corpus:decisions:write") as h:
            response = client.post("/memory/index", params=PUBLISH, headers=BEARER)
        assert response.status_code == 200, response.text
        settings = real_get_settings()
        bucket, key = h.minio.get_object.call_args.args[:2]
        assert (bucket, key) == (settings.minio_private_bucket, OWN_KEY)
        assert bucket != settings.minio_shared_bucket

    def test_accepted_publish_is_audited_with_tier_and_source_key(
        self, client: TestClient
    ) -> None:
        """Neuter: audit the SOURCE tier, or drop ``source_key`` -> reddens."""
        with _caller("memory:episodic:write memory:corpus:decisions:write") as h:
            response = client.post("/memory/index", params=PUBLISH, headers=BEARER)
        assert response.status_code == 200, response.text
        row = h.audit_index.await_args.kwargs
        assert (row["tier"], row["key"], row["outcome"]) == (
            "corpus",
            OWN_KEY,
            "success",
        )
        assert row["detail_extra"]["source_key"] == OWN_KEY

    def test_plain_index_audit_carries_no_source_key(self, client: TestClient) -> None:
        with _caller("memory:episodic:write") as h:
            response = client.post(
                "/memory/index",
                params={"file": OWN_KEY, "collections": "decisions"},
                headers=BEARER,
            )
        assert response.status_code == 200, response.text
        row = h.audit_index.await_args.kwargs
        assert row["tier"] == "private"
        assert "source_key" not in row["detail_extra"]

    def test_admin_publishes_without_the_granular_scope(
        self, client: TestClient
    ) -> None:
        with _caller("memory:episodic:write audittrace:admin") as h:
            response = client.post("/memory/index", params=PUBLISH, headers=BEARER)
        assert response.status_code == 200, response.text
        assert response.json()["tier"] == "corpus"
        assert {
            m["tier"] for m in h.collection.upsert.call_args.kwargs["metadatas"]
        } == {"corpus"}


class TestPublishTombstoneFollowsTheSource:
    def test_tombstone_is_checked_on_the_private_source(
        self, client: TestClient
    ) -> None:
        """Neuter: pass the TARGET tier -> the corpus row is consulted for a private source."""
        spy = AsyncMock(return_value=False)
        with (
            _caller("memory:episodic:write memory:corpus:decisions:write"),
            patch("audittrace.routes.memory.source_is_tombstoned", spy),
        ):
            response = client.post("/memory/index", params=PUBLISH, headers=BEARER)
        assert response.status_code == 200, response.text
        assert spy.await_args is not None
        assert spy.await_args.args[-1] == "private"


class TestRefusedPublishIsAudited:
    def test_403_names_the_scope_and_leaves_an_audit_row(
        self, client: TestClient
    ) -> None:
        """Neuter: return the 403 without ``refuse_publish`` -> no ``failed`` row."""
        with _caller("memory:episodic:write") as h:
            response = client.post("/memory/index", params=PUBLISH, headers=BEARER)
        assert response.status_code == 403, response.text
        assert "memory:corpus:decisions:write" in response.json()["detail"]
        row = h.audit_refusal.await_args.kwargs
        assert (row["tier"], row["key"], row["outcome"], row["collection"]) == (
            "corpus",
            OWN_KEY,
            "failed",
            "decisions",
        )
        assert row["user"].user_id == SUB
        assert row["detail_extra"]["total_chunks"] == 0
        h.minio.get_object.assert_not_called()
        h.collection.upsert.assert_not_called()
        h.audit_index.assert_not_awaited()

    def test_a_plain_index_403_is_unchanged_and_not_a_publish(
        self, client: TestClient
    ) -> None:
        """A corpus-prefixed key without the scope keeps its legacy 403 and writes no publish row."""
        with _caller("memory:episodic:write") as h:
            response = client.post(
                "/memory/index",
                params={"file": "episodic/shared.md", "collections": "decisions"},
                headers=BEARER,
            )
        assert response.status_code == 403, response.text
        h.audit_refusal.assert_not_awaited()


class TestPublishRefusals:
    @pytest.mark.parametrize(
        "params",
        [
            {
                "file": "episodic/shared.md",
                "collections": "decisions",
                "promote": "corpus",
            },
            {
                "file": f"quarantine/{SUB}/scan-1/report.pdf",
                "collections": "ai_research_papers",
                "promote": "corpus",
            },
            {
                "file": f"{SUB}/quarantine/scan-1/report.pdf",
                "collections": "ai_research_papers",
                "promote": "corpus",
            },
            {
                "file": "other-sub/episodic/x.md",
                "collections": "decisions",
                "promote": "corpus",
            },
            {"collections": "decisions", "promote": "corpus"},
            {"file": OWN_KEY, "collections": "decisions", "promote": "private"},
        ],
        ids=[
            "shared-key",
            "quarantine-key",
            "own-sub-quarantine-layer",
            "foreign-sub-key",
            "bulk",
            "promote-private",
        ],
    )
    def test_is_400_and_nothing_is_read_or_written(
        self, client: TestClient, params: dict[str, str]
    ) -> None:
        """Neuter: drop the own-key rule or the bulk rule -> a read or a write happens."""
        with _caller(
            "memory:episodic:write audittrace:admin memory:corpus:decisions:write"
        ) as h:
            response = client.post("/memory/index", params=params, headers=BEARER)
        assert response.status_code == 400, response.text
        h.minio.get_object.assert_not_called()
        h.collection.upsert.assert_not_called()
        h.audit_index.assert_not_awaited()


class TestResolveIndexTiers:
    def test_bulk_is_corpus_without_a_layer(self) -> None:
        assert resolve_index_tiers(None, SUB, None) == IndexTiers(
            "corpus", "corpus", None
        )

    def test_own_key_is_private_for_both_tiers(self) -> None:
        assert resolve_index_tiers(OWN_KEY, SUB, None) == IndexTiers(
            "private", "private", MemoryLayer.episodic
        )

    def test_shared_key_is_corpus_for_both_tiers(self) -> None:
        assert resolve_index_tiers("procedural/SKILL-x.md", SUB, None) == IndexTiers(
            "corpus", "corpus", MemoryLayer.procedural
        )

    def test_publish_reads_private_and_writes_corpus(self) -> None:
        assert resolve_index_tiers(OWN_KEY, SUB, "corpus") == IndexTiers(
            "private", "corpus", MemoryLayer.episodic, publishing=True
        )

    def test_a_prefix_of_the_sub_is_not_the_own_key(self) -> None:
        """``curator-sub-2/...`` starts with ``curator-sub`` but not with ``curator-sub/``."""
        with pytest.raises(HTTPException) as refused:
            resolve_index_tiers("curator-sub-2/episodic/x.md", SUB, "corpus")
        assert refused.value.status_code == 400

    def test_the_decision_is_frozen(self) -> None:
        tiers = resolve_index_tiers(OWN_KEY, SUB, None)
        with pytest.raises(AttributeError):
            tiers.target = "corpus"  # type: ignore[misc]
