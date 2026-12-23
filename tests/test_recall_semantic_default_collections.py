"""#508 — chat recall (``recall_semantic``) must reach the ``semantic`` collection.

Live finding 2026-12-23: a note published to collection ``semantic`` with
``promote=corpus`` (tier corpus) was unreachable from chat because the
production default recall list omitted ``semantic``. This test builds the
REAL ``ChromaSemanticService`` over the in-repo fake Chroma using the SAME
``DEFAULT_RECALL_COLLECTIONS`` object ``dependencies.py`` wires, and calls
the tool through ``invoke_tool`` (the /v1 tool-loop path).

Falsifiable: removing ``"semantic"`` from ``DEFAULT_RECALL_COLLECTIONS``
fails the corpus test; dropping the per-user ``where`` on the private tier
fails the isolation test.
"""

from __future__ import annotations

import importlib
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

import audittrace.dependencies as dependencies
import audittrace.tools.memory_handlers as handlers_mod
from audittrace.db.factory import MockChromaDBFactory
from audittrace.dependencies import DEFAULT_RECALL_COLLECTIONS, create_test_container
from audittrace.identity import sentinel_user_context
from audittrace.services.context_builder import DefaultContextBuilder
from audittrace.services.conversational import MockConversationalService
from audittrace.services.episodic import MockEpisodicService
from audittrace.services.memory_manifest import MockMemoryManifestService
from audittrace.services.procedural import MockProceduralService
from audittrace.services.semantic import ChromaSemanticService
from audittrace.tools import get_tool_by_name, invoke_tool, reset_registry_for_tests


@pytest.fixture(autouse=True)
def _fresh_registry_with_handlers():
    reset_registry_for_tests()
    importlib.reload(handlers_mod)
    yield
    reset_registry_for_tests()


def _user(user_id: str):
    return replace(
        sentinel_user_context(),
        user_id=user_id,
        is_admin=False,
        scopes=("memory:semantic:read",),
    )


async def _seeded_service(monkeypatch) -> ChromaSemanticService:
    """Real ``ChromaSemanticService`` over fake Chroma, default list as wired."""
    monkeypatch.setattr(
        "audittrace.services.semantic.embed_via_nomic",
        AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]),
    )
    client = await MockChromaDBFactory().get_client()
    corpus = await client.get_or_create_collection(name="semantic_corpus_v2")
    await corpus.add(
        ids=["semantic:lantern.md:0"],
        documents=["The Lantern Room seats forty guests"],
        metadatas=[{"source": "lantern.md", "tier": "corpus", "user_id": "curator"}],
    )
    private = await client.get_or_create_collection(name="semantic_v2")
    await private.add(
        ids=["semantic:a-note.md:0"],
        documents=["user A private note"],
        metadatas=[{"source": "a-note.md", "tier": "private", "user_id": "user-a"}],
    )
    return ChromaSemanticService(
        client=client, default_collections=list(DEFAULT_RECALL_COLLECTIONS)
    )


async def _recall(monkeypatch, user_id: str) -> set[str]:
    service = await _seeded_service(monkeypatch)
    c = create_test_container()
    c._instances["semantic"] = service
    monkeypatch.setattr(dependencies, "container", c)
    tool = get_tool_by_name("recall_semantic")
    result, _ = await invoke_tool(
        _user(user_id), tool, {"query": "Lantern Room seats", "k": 10}, "s-508"
    )
    return {m["id"] for m in result["matches"]}


async def _context(monkeypatch, user_id: str) -> str:
    """Inject-mode path: DefaultContextBuilder -> ChromaSemanticService.search."""
    builder = DefaultContextBuilder(
        episodic=MockEpisodicService(),
        procedural=MockProceduralService(),
        conversational=MockConversationalService(),
        semantic=await _seeded_service(monkeypatch),
        manifest=MockMemoryManifestService(),
    )
    context, _ = await builder.build_system_context_with_stats(
        _user(user_id), query="Lantern Room seats"
    )
    return context


async def test_corpus_semantic_doc_reachable_by_non_author(monkeypatch):
    sources = await _recall(monkeypatch, "someone-else")
    assert "semantic:lantern.md:0" in sources


async def test_private_semantic_doc_not_leaked_to_other_user(monkeypatch):
    sources = await _recall(monkeypatch, "user-b")
    assert "semantic:a-note.md:0" not in sources
    assert (
        "semantic:lantern.md:0" in sources
    )  # recall works at all (non-vacuous isolation)


async def test_private_semantic_doc_reachable_by_its_owner(monkeypatch):
    sources = await _recall(monkeypatch, "user-a")
    assert "semantic:a-note.md:0" in sources


async def test_context_path_corpus_semantic_doc_reaches_non_author(monkeypatch):
    context = await _context(monkeypatch, "someone-else")
    assert "The Lantern Room seats forty guests" in context


async def test_context_path_private_semantic_doc_not_in_other_users_context(
    monkeypatch,
):
    context = await _context(monkeypatch, "user-b")
    assert "user A private note" not in context
    assert "The Lantern Room seats forty guests" in context  # non-vacuous


async def test_context_path_owner_sees_own_private_semantic_doc(monkeypatch):
    context = await _context(monkeypatch, "user-a")
    assert "user A private note" in context


def test_default_list_keeps_existing_entries_in_order():
    assert DEFAULT_RECALL_COLLECTIONS[:5] == (
        "decisions",
        "skills",
        "ai_research",
        "ai_research_papers",
        "scm_coursework",
    )
