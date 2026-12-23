"""#508 round 3: a note a curator PUBLISHED must be recalled by another user.

Live finding 2026-12-23 (rc5 verify): ``POST /memory/index?file=<own episodic
key>&promote=corpus`` answered 200 (``chunks_indexed=1``), yet another user's
``recall_semantic`` never found the note. The chunk was stamped
``tier="corpus"`` but written to the PRIVATE physical collection
(``semantic_v2``), where recall reads only rows owned by the caller; recall
reads the corpus tier from the separate ``semantic_corpus_v2`` (ADR-062 D1).

This test drives the REAL route and the REAL ``ChromaSemanticService`` over ONE
in-memory Chroma, so the write target and the read target are not both assumed.
Round 4 (operator decision B): the publish route stores the note in the PRIVATE
physical collection stamped ``tier="corpus"``; recall reads rows stamped corpus
there (a third flat-equality read), labels them ``corpus`` for every caller
(admin included), returns each ONCE, and never reaches a private-stamped row or
a soft-deleted one.

Falsifiable: drop the stamped read (search, search_page relevance, search_page
enumeration), the dedupe or the stored-stamp label and the named tests fail;
drop the per-user ``where`` on the private tier and the isolation tests fail.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import audittrace.dependencies as dependencies
import audittrace.tools.memory_handlers as handlers_mod
from audittrace.db.factory import MockChromaDBFactory
from audittrace.dependencies import DEFAULT_RECALL_COLLECTIONS, create_test_container
from audittrace.identity import sentinel_user_context
from audittrace.services.semantic import ChromaSemanticService
from audittrace.tools import get_tool_by_name, invoke_tool, reset_registry_for_tests

CURATOR = "a9dd05ac-curator"
PUBLISHED_KEY = f"{CURATOR}/episodic/lantern-room-curator-check.md"
PRIVATE_KEY = f"{CURATOR}/episodic/curator-private-draft.md"
BEARER = {"Authorization": "Bearer fake-token"}
PUBLISHED_TEXT = b"# Lantern Room\n\nThe Lantern Room seats forty guests.\n"
PRIVATE_TEXT = b"# Draft\n\nThe Lantern Room draft is unpublished and private.\n"


@pytest.fixture(autouse=True)
def _fresh_registry_with_handlers() -> Iterator[None]:
    reset_registry_for_tests()
    importlib.reload(handlers_mod)
    yield
    reset_registry_for_tests()


@pytest.fixture(autouse=True)
def _mock_nomic_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    embed = AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts])
    monkeypatch.setattr("audittrace.routes.memory.embed_via_nomic", embed)
    monkeypatch.setattr("audittrace.services.semantic.embed_via_nomic", embed)


@contextmanager
def _curator(chroma_client: Any, key: str, body: bytes, scope: str) -> Iterator[None]:
    """The curator's JWT (no admin), the object *key* holding *body*, one shared Chroma."""
    response = MagicMock()
    response.read.return_value = body
    response.__enter__.return_value = response
    minio = MagicMock()
    minio.get_object.return_value = response
    with (
        patch("audittrace.auth.get_settings") as settings,
        patch("audittrace.auth._get_jwks_keys", return_value=["fake-key"]),
        patch(
            "audittrace.auth._decode_jwt_with_allowed_issuers",
            return_value={"sub": CURATOR, "scope": scope},
        ),
        patch("audittrace.routes.memory._get_minio_client", return_value=minio),
        patch("audittrace.routes.memory.get_chromadb", return_value=chroma_client),
    ):
        settings.return_value = MagicMock(auth_enabled=True, auth_required=True)
        yield


def _post_index(client: TestClient, key: str, **extra: str) -> Any:
    return client.post(
        "/memory/index",
        params={"file": key, "collections": "semantic", **extra},
        headers=BEARER,
    )


def _service(chroma_client: Any, manifest: Any = None) -> ChromaSemanticService:
    return ChromaSemanticService(
        client=chroma_client,
        default_collections=list(DEFAULT_RECALL_COLLECTIONS),
        manifest=manifest,
    )


def _user(user_id: str, *, admin: bool = False) -> Any:
    return replace(
        sentinel_user_context(),
        user_id=user_id,
        is_admin=admin,
        scopes=("memory:semantic:read",),
    )


class _Tombstone:
    """Manifest stub: every storage key naming chunk *chunk_id* is soft-deleted."""

    def __init__(self, chunk_id: str) -> None:
        self._chunk_id = chunk_id

    async def get_deleted_keys(self, _layer: str, keys: Any) -> set[str]:
        return {k for k in keys if k.endswith(self._chunk_id)}


async def _recall_ids(
    chroma_client: Any, user_id: str, *, admin: bool = False
) -> dict[str, str]:
    """``recall_semantic`` as *user_id*, default collections: chunk id -> tier.

    The ids come from the tool (the /v1 tool-loop path); the tier comes from the
    same service's ``search_page``, because the tool result does not carry it.
    """
    service = _service(chroma_client)
    container = create_test_container()
    container._instances["semantic"] = service
    user = _user(user_id, admin=admin)
    with patch.object(dependencies, "container", container):
        result, _ = await invoke_tool(
            user,
            get_tool_by_name("recall_semantic"),
            {"query": "Lantern Room", "k": 20},
            "s-508-r3",
        )
    page = await service.search_page(user, "Lantern Room", k=20)
    tiers = {d.metadata["chunk_id"]: d.metadata["tier"] for d in page.matches}
    assert {m["id"] for m in result["matches"]} == set(tiers)
    return tiers


async def _search_tiers(
    service: ChromaSemanticService, user: Any
) -> list[tuple[str, str]]:
    """``search()`` -> sorted (chunk id, tier) pairs (the context-builder path)."""
    docs = await service.search(user, "Lantern Room", k=20)
    return sorted((d.metadata["chunk_id"], d.metadata["tier"]) for d in docs)


async def _page_tiers(
    service: ChromaSemanticService, user: Any, **kwargs: Any
) -> tuple[list[tuple[str, str]], int]:
    page = await service.search_page(user, "Lantern Room", k=20, **kwargs)
    pairs = sorted((d.metadata["chunk_id"], d.metadata["tier"]) for d in page.matches)
    return pairs, page.total


async def _publish(client: TestClient, chroma: Any) -> None:
    with _curator(
        chroma,
        PUBLISHED_KEY,
        PUBLISHED_TEXT,
        "memory:episodic:write memory:corpus:semantic:write",
    ):
        response = _post_index(client, PUBLISHED_KEY, promote="corpus")
    assert response.status_code == 200, response.text


async def _draft(client: TestClient, chroma: Any) -> None:
    with _curator(chroma, PRIVATE_KEY, PRIVATE_TEXT, "memory:episodic:write"):
        assert _post_index(client, PRIVATE_KEY).status_code == 200


async def _published_id(chroma: Any) -> str:
    """The ONE chunk id stamped corpus in the private physical collection."""
    col = await chroma.get_or_create_collection(name="semantic_v2")
    got = await col.get(where={"tier": "corpus"})
    assert len(got["ids"]) == 1, got["ids"]
    return str(got["ids"][0])


async def _private_id(chroma: Any) -> str:
    col = await chroma.get_or_create_collection(name="semantic_v2")
    got = await col.get(where={"tier": "private"})
    assert len(got["ids"]) == 1, got["ids"]
    return str(got["ids"][0])


async def test_published_note_is_recalled_by_another_user_as_corpus(
    client: TestClient,
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    with _curator(
        chroma,
        PUBLISHED_KEY,
        PUBLISHED_TEXT,
        "memory:episodic:write memory:corpus:semantic:write",
    ):
        response = _post_index(client, PUBLISHED_KEY, promote="corpus")
    assert response.status_code == 200, response.text
    assert response.json()["tier"] == "corpus"

    seen = await _recall_ids(chroma, "someone-else")
    assert seen, "the published note was not recalled at all"
    assert set(seen.values()) == {"corpus"}, seen


async def test_unpublished_private_note_is_not_recalled_by_another_user(
    client: TestClient,
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    with _curator(
        chroma,
        PUBLISHED_KEY,
        PUBLISHED_TEXT,
        "memory:episodic:write memory:corpus:semantic:write",
    ):
        assert _post_index(client, PUBLISHED_KEY, promote="corpus").status_code == 200
    with _curator(chroma, PRIVATE_KEY, PRIVATE_TEXT, "memory:episodic:write"):
        assert _post_index(client, PRIVATE_KEY).status_code == 200

    other = await _recall_ids(chroma, "someone-else")
    owner = await _recall_ids(chroma, CURATOR)
    assert set(other.values()) == {"corpus"}, other  # non-vacuous: published note seen
    assert list(owner.values()).count("private") == 1, owner  # the owner sees the draft
    assert list(owner.values()).count("corpus") == 1, owner


async def test_search_returns_the_published_note_to_another_user_as_corpus(
    client: TestClient,
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    await _publish(client, chroma)
    pid = await _published_id(chroma)
    pairs = await _search_tiers(_service(chroma), _user("someone-else"))
    assert pairs == [(pid, "corpus")]


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # relevance / asc: the _query_tier path
        {"sort": "recency"},  # enumeration: the _get_tier path
        {"sort": "id", "order": "asc"},  # enumeration again, other key
    ],
    ids=["relevance-asc", "recency", "id-asc"],
)
async def test_search_page_returns_the_published_note_to_another_user(
    client: TestClient, kwargs: dict[str, str]
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    await _publish(client, chroma)
    await _draft(client, chroma)
    pid = await _published_id(chroma)
    pairs, total = await _page_tiers(_service(chroma), _user("someone-else"), **kwargs)
    assert pairs == [(pid, "corpus")]
    assert total == 1


@pytest.mark.parametrize(
    "kwargs", [{}, {"sort": "recency"}], ids=["relevance-asc", "recency"]
)
async def test_the_publishing_curator_sees_the_published_row_once_as_corpus(
    client: TestClient, kwargs: dict[str, str]
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    await _publish(client, chroma)
    await _draft(client, chroma)
    pid, draft = await _published_id(chroma), await _private_id(chroma)
    service = _service(chroma)
    pairs, total = await _page_tiers(service, _user(CURATOR), **kwargs)
    assert pairs == sorted([(pid, "corpus"), (draft, "private")])
    assert total == 2
    assert await _search_tiers(service, _user(CURATOR)) == sorted(
        [(pid, "corpus"), (draft, "private")]
    )


@pytest.mark.parametrize(
    "kwargs", [{}, {"sort": "recency"}], ids=["relevance-asc", "recency"]
)
async def test_an_admin_sees_the_published_row_once_labelled_corpus(
    client: TestClient, kwargs: dict[str, str]
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    await _publish(client, chroma)
    await _draft(client, chroma)
    pid, draft = await _published_id(chroma), await _private_id(chroma)
    service = _service(chroma)
    admin = _user("an-admin", admin=True)
    expected = sorted([(pid, "corpus"), (draft, "private")])
    pairs, total = await _page_tiers(service, admin, **kwargs)
    assert pairs == expected
    assert total == 2
    assert await _search_tiers(service, admin) == expected


async def test_a_soft_deleted_published_note_is_not_returned_to_another_user(
    client: TestClient,
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    await _publish(client, chroma)
    await _draft(client, chroma)
    service = _service(chroma, manifest=_Tombstone(await _published_id(chroma)))
    other = _user("someone-else")
    assert await _search_tiers(service, other) == []
    for kwargs in ({}, {"sort": "recency"}):
        assert await _page_tiers(service, other, **kwargs) == ([], 0)


async def test_a_private_stamped_row_is_never_returned_to_another_user(
    client: TestClient,
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    await _draft(client, chroma)  # A's note, stamped private, NOT published
    service = _service(chroma)
    other = _user("someone-else")
    assert await _search_tiers(service, other) == []
    for kwargs in ({}, {"sort": "recency"}):
        assert await _page_tiers(service, other, **kwargs) == ([], 0)


async def test_a_writer_without_the_corpus_scope_cannot_publish_so_nothing_is_recalled(
    client: TestClient,
) -> None:
    """Trust boundary: the corpus stamp is server-set and gated by the corpus
    write scope (also ``test_memory_index_tiers.py::TestRefusedPublishIsAudited``
    and ``test_semantic_service.py`` forged-metadata tests)."""
    chroma = await MockChromaDBFactory().get_client()
    with _curator(chroma, PUBLISHED_KEY, PUBLISHED_TEXT, "memory:episodic:write"):
        response = _post_index(client, PUBLISHED_KEY, promote="corpus")
    assert response.status_code == 403, response.text
    service = _service(chroma)
    assert await _search_tiers(service, _user("someone-else")) == []
