"""WU-B row A3 with REAL physical ids: no user id reaches the stored sources.

A private chunk is stored as ``{owner sub}__{id}``, so copying the ChromaDB id into
``recall_matches`` serves the owner's ``sub``. These tests use the ids the real index
route writes (or that exact shape) and assert absence on the serialised row and on both
evidence responses.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import tests.test_corpus_publish_recall_e2e as corpus
from audittrace.db.factory import MockChromaDBFactory
from audittrace.tools.cache import ToolResultCache
from tests._evidence_rig import bearer, get, identity
from tests.test_chat_proxy import (
    _patch_async_client,
    _patch_tool_loop_client,
    _SequencedClient,
    _SequencedStreamClient,
    _sse_content_lines,
    _sse_tool_call_lines,
    _tools_mode_response_text,
    _tools_mode_tool_call_response,
)
from tests.test_recall_sources_capture import (  # noqa: F401  (fixtures)
    MID,
    RECALL_TOOLS,
    _no_corpus_status,
    _registry,
    cache,
    cacheable,
    chat_mode,
    doc,
    run,
    serve,
    tool_rows,
)

CALLER = "7c1e2b40-9d51-4a0e-8f27-31c6a5b0d9e4"
OWNER = "a9dd05ac-5b1f-4f6e-9c2d-70a1e4b8c355"
ASK = "audittrace:query audittrace:audit memory:semantic:read"


async def _index(chroma: Any, sub: str, name: str, *, corpus_tier: bool) -> None:
    """The REAL index route writes ``name`` as ``sub``."""
    key = f"{sub}/episodic/{name}"
    body = f"# {name}\n\nThe Lantern Room note {name}.\n".encode()
    scope = "memory:episodic:write"
    extra: dict[str, str] = {}
    if corpus_tier:
        scope += " memory:corpus:semantic:write"
        extra["promote"] = "corpus"
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(corpus, "CURATOR", sub)
        with corpus._curator(chroma, key, body, scope):
            client = _index.client  # type: ignore[attr-defined]
            response = corpus._post_index(client, key, **extra)
    assert response.status_code == 200, response.text


async def _physical_ids(chroma: Any) -> list[str]:
    handle = await chroma.get_or_create_collection(name="semantic_v2")
    return list((await handle.get())["ids"])


def _turn(client: Any, *, stream: bool, sub: str, scope: str) -> None:
    args = '{"query": "lantern room"}'
    fake: Any
    if stream:
        fake = _SequencedStreamClient(
            [
                _sse_tool_call_lines("recall_semantic", args),
                _sse_content_lines(["ok"]),
            ]
        )
    else:
        fake = _SequencedClient(
            [
                _tools_mode_tool_call_response("recall_semantic", args),
                _tools_mode_response_text("ok"),
            ]
        )
    with identity(sub, scope), _patch_tool_loop_client(fake), _patch_async_client(fake):
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "q",
                "messages": [{"role": "user", "content": "lantern room?"}],
                "stream": stream,
            },
            headers={**bearer(sub), "X-AuditTrace-Message-Id": MID},
        )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize("admin", [True, False], ids=["admin", "non-admin"])
async def test_no_user_id_in_recorded_sources_of_a_chat_turn(
    client: Any,
    test_container: Any,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    admin: bool,
) -> None:
    """An admin recalls another owner's private note; a non-admin recalls their own
    private note and a corpus note. Neuter: store the physical id -> RED."""
    embed = corpus.AsyncMock(
        side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]
    )
    monkeypatch.setattr("audittrace.routes.memory.embed_via_nomic", embed)
    monkeypatch.setattr("audittrace.services.semantic.embed_via_nomic", embed)
    monkeypatch.setattr(_index, "client", client, raising=False)
    chroma = await MockChromaDBFactory().get_client()
    if admin:
        await _index(chroma, OWNER, "their-draft.md", corpus_tier=False)
        expected = [(OWNER, "their-draft.md", "private", False)]
    else:
        await _index(chroma, CALLER, "own-note.md", corpus_tier=False)
        await _index(chroma, OWNER, "shared-note.md", corpus_tier=True)
        expected = [
            (CALLER, "own-note.md", "private", True),
            (OWNER, "shared-note.md", "corpus", False),
        ]
    physical = await _physical_ids(chroma)
    prefixed = [i for i in physical if i.startswith((f"{OWNER}__", f"{CALLER}__"))]
    assert prefixed, "precondition: private chunks carry the owner prefix"
    test_container._instances["semantic"] = corpus._service(chroma)

    scope = f"{ASK} audittrace:admin" if admin else ASK
    with chat_mode(monkeypatch, "tools"):
        _turn(client, stream=stream, sub=CALLER, scope=scope)

    (row,) = await tool_rows()
    assert row.recall_matches is not None
    by_interaction = get(
        client, f"/evidence/interactions/{row.interaction_id}", CALLER, scope
    )
    by_message = get(client, f"/evidence/messages/{MID}", CALLER, scope)
    assert by_interaction.status_code == by_message.status_code == 200
    for serialised in (
        json.dumps(row.recall_matches),
        json.dumps(by_interaction.json()["sources"]["items"]),
        json.dumps(by_message.json()["sources"]["items"]),
    ):
        assert CALLER not in serialised
        assert OWNER not in serialised

    seen = {
        (m["source_ref"], m["tier"], m["owner_is_caller"]) for m in row.recall_matches
    }
    assert seen == {(name, tier, own) for _, name, tier, own in expected}
    logical = {i.split("__", 1)[1] if i in prefixed else i for i in physical}
    assert {m["id"] for m in row.recall_matches} <= logical
    assert [i["id"] for i in by_message.json()["sources"]["items"]] == [
        m["id"] for m in row.recall_matches
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECALL_TOOLS)
async def test_the_source_pointer_fallback_is_the_logical_id(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A private chunk with no file/source/title: ``source_ref`` falls back to the
    chunk id. Neuter: copy ``source_ref`` verbatim -> RED."""
    bare = doc("x", owner=OWNER, chunk_id=f"{OWNER}__8b71c414")
    for key in ("file", "source"):
        del bare.metadata[key]
    corpus_doc = doc("y.md", owner=OWNER, tier="corpus", chunk_id="corp__8b71")
    serve(monkeypatch, bare, corpus_doc)

    record = await run(name, CALLER)

    assert record.recall_matches is not None
    assert [(m["id"], m["source_ref"]) for m in record.recall_matches] == [
        ("8b71c414", "8b71c414"),
        ("corp__8b71", "y.md"),
    ]


@pytest.mark.asyncio
async def test_a_cache_hit_stores_the_callers_logical_id(
    monkeypatch: pytest.MonkeyPatch,
    cache: ToolResultCache,  # noqa: F811
) -> None:
    """A hit has no sidecar; a non-admin's cached result holds only their own
    private chunks and corpus ones. Neuter: drop the caller fallback -> RED."""
    cacheable(monkeypatch, "recall_semantic")
    bare = doc("x", owner=CALLER, chunk_id=f"{CALLER}__8b71c414")
    for key in ("file", "source"):
        del bare.metadata[key]
    serve(monkeypatch, bare)

    miss = await run("recall_semantic", CALLER)
    hit = await run("recall_semantic", CALLER)

    for record in (miss, hit):
        assert record.recall_matches is not None
        assert [(m["id"], m["source_ref"]) for m in record.recall_matches] == [
            ("8b71c414", "8b71c414")
        ]
    assert hit.recall_matches is not None
    assert hit.recall_matches[0]["tier"] is None
