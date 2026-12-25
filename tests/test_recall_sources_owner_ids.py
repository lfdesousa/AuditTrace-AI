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

import audittrace.tools.memory_handlers as handlers
import tests.test_corpus_publish_recall_e2e as corpus
from audittrace.db.factory import MockChromaDBFactory
from audittrace.routes._memory_tool_loop import _UNTRUSTED_DATA_PREFIX
from audittrace.routes._sources_trailer import (
    SOURCES_TRAILER_LABEL,
    _extract_source_refs,
)
from audittrace.tools.cache import ToolResultCache
from tests._evidence_rig import bearer, get, identity
from tests.test_chat_proxy import (
    _parse_sse_deltas,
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
    trailer_refs,
)
from tests.test_wu5_promoted_durable_recall import _promote, _upload_session_doc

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


def _turn(
    client: Any, *, stream: bool, sub: str, scope: str, tool: str = "recall_semantic"
) -> str:
    """One recall turn through the real /v1 route; returns the content the console sees."""
    args = '{"query": "lantern room"}'
    fake: Any
    if stream:
        fake = _SequencedStreamClient(
            [
                _sse_tool_call_lines(tool, args),
                _sse_content_lines(["ok"]),
            ]
        )
    else:
        fake = _SequencedClient(
            [
                _tools_mode_tool_call_response(tool, args),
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
    if not stream:
        return str(response.json()["choices"][0]["message"]["content"])
    return "".join(
        c["choices"][0]["delta"].get("content", "")
        for c in _parse_sse_deltas(response.content.decode())
        if c.get("choices") and c["choices"][0].get("delta")
    )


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


# ───────── r3: every owner prefix stripped, and the trailer prints the same id ─────

#: The documents with no file / source / title, one per shipped write path.
WRITE_PATHS = ("rest", "mcp", "promote")
READ_ALL = f"{ASK} memory:episodic:read memory:procedural:read"  # recall_decisions too


def _answer(stream: bool) -> str:
    """The content before the trailer (a stream also shows the tool round's text)."""
    return "<think>recall</think>ok" if stream else "ok"


def _write_bare(client: Any, how: str, sub: str) -> str:
    """Write a private note with no file metadata through the REAL route; returns
    the tool that recalls it."""
    note = "lantern room seats 42"
    if how == "rest":
        with identity(sub, "memory:semantic:write"):
            response = client.post(
                "/memory/semantic",
                json={
                    "collection": "decisions",
                    "document_id": "lantern_seats",
                    "text": note,
                    "title": "Lantern",
                },
                headers=bearer(sub),
            )
        tool = "recall_decisions"
    elif how == "mcp":
        scope = "memory:decisions:write memory:semantic:write memory:episodic:write"
        with identity(sub, scope):
            response = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "write_decision",
                        "arguments": {
                            "document_id": "lantern_seats",
                            "text": note,
                            "title": "Lantern",
                        },
                    },
                },
                headers=bearer(sub),
            )
        assert response.json()["result"].get("isError") is not True, response.text
        tool = "recall_decisions"
    else:
        _upload_session_doc(
            client, sub=sub, filename="lantern.md", content=note.encode()
        )
        response = _promote(
            client,
            sub=sub,
            scope="memory:semantic:write",
            payload={"filename": "lantern.md", "target_layer": "semantic"},
        )
        tool = "recall_semantic"
    assert response.status_code == 200, response.text
    return tool


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize("admin", [True, False], ids=["admin", "own"])
@pytest.mark.parametrize("how", WRITE_PATHS)
async def test_a_document_without_a_file_name_shows_no_user_id(
    client: Any,
    test_container: Any,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    admin: bool,
    stream: bool,
) -> None:
    """A2 + A3: the record, both evidence responses and the trailer line carry the
    same short id and no user ``sub``. Neuters: strip one prefix only -> RED
    (promote); print the physical id in the trailer -> RED."""
    embed = corpus.AsyncMock(
        side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]
    )
    monkeypatch.setattr("audittrace.services.semantic.embed_via_nomic", embed)
    chroma = await MockChromaDBFactory().get_client()
    test_container._instances["semantic"] = corpus._service(chroma)
    owner = OWNER if admin else CALLER
    tool = _write_bare(client, how, owner)
    scope = f"{READ_ALL} audittrace:admin" if admin else READ_ALL

    with chat_mode(monkeypatch, "tools"):
        content = _turn(client, stream=stream, sub=CALLER, scope=scope, tool=tool)

    (row,) = [r for r in await tool_rows() if r.tool_name == tool]
    short = "lantern.md" if how == "promote" else "lantern_seats"
    assert [(m["id"], m["source_ref"]) for m in row.recall_matches or []] == [
        (short, short)
    ]
    assert content == f"{_answer(stream)}\n\n**{SOURCES_TRAILER_LABEL}**\n- {short}"
    assert trailer_refs(content) == [m["source_ref"] for m in row.recall_matches or []]
    by_interaction = get(
        client, f"/evidence/interactions/{row.interaction_id}", CALLER, scope
    )
    by_message = get(client, f"/evidence/messages/{MID}", CALLER, scope)
    assert by_interaction.status_code == by_message.status_code == 200
    for serialised in (
        content,
        json.dumps(row.recall_matches),
        json.dumps(by_interaction.json()["sources"]["items"]),
        json.dumps(by_message.json()["sources"]["items"]),
    ):
        assert CALLER not in serialised
        assert OWNER not in serialised


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
async def test_the_trailer_of_named_files_and_corpus_notes_is_unchanged(
    client: Any,
    test_container: Any,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """Regression guard: indexed files print their file name, byte for byte as
    before. Neuter: print the id for every match -> RED."""
    embed = corpus.AsyncMock(
        side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]
    )
    monkeypatch.setattr("audittrace.routes.memory.embed_via_nomic", embed)
    monkeypatch.setattr("audittrace.services.semantic.embed_via_nomic", embed)
    monkeypatch.setattr(_index, "client", client, raising=False)
    chroma = await MockChromaDBFactory().get_client()
    await _index(chroma, CALLER, "own-note.md", corpus_tier=False)
    await _index(chroma, OWNER, "shared-note.md", corpus_tier=True)
    test_container._instances["semantic"] = corpus._service(chroma)

    with chat_mode(monkeypatch, "tools"):
        content = _turn(client, stream=stream, sub=CALLER, scope=ASK)

    (row,) = await tool_rows()
    refs = [m["source_ref"] for m in row.recall_matches or []]
    assert sorted(refs) == ["own-note.md", "shared-note.md"]
    assert content == (
        f"{_answer(stream)}\n\n**{SOURCES_TRAILER_LABEL}**\n"
        + "\n".join(f"- {r}" for r in refs)
    )


def _bare(chunk_id: str, *, owner: str) -> Any:
    bare = doc("x", owner=owner, chunk_id=chunk_id)
    for key in ("file", "source"):
        del bare.metadata[key]
    return bare


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECALL_TOOLS)
async def test_only_the_trailer_line_changes_for_a_fallback_match(
    monkeypatch: pytest.MonkeyPatch,
    cache: ToolResultCache,  # noqa: F811
    name: str,
) -> None:
    """The model's tool message, the cache value and ``result_summary`` keep the
    physical id; the trailer refs and the record are short, on a miss and on a
    hit, deduplicated in first-seen order. Neuter: rewrite the model-visible
    result -> RED; trailer refs from the raw result -> RED."""
    cacheable(monkeypatch, name)
    doubled = f"{CALLER}__{CALLER}__lantern.md"
    single = f"{CALLER}__lantern.md"
    serve(
        monkeypatch,
        _bare(doubled, owner=CALLER),
        doc("y.md", owner=OWNER, tier="corpus"),
        _bare(single, owner=CALLER),
    )

    messages: list[dict[str, Any]] = []
    miss = await run(name, CALLER, messages=messages)
    hit = await run(name, CALLER, messages=messages)

    redis = cache._redis
    (key,) = redis.keys("*")
    cached = json.loads(redis.get(key))
    for message in messages:
        result = json.loads(message["content"][len(_UNTRUSTED_DATA_PREFIX) :])
        assert result == cached
        assert [m["source_ref"] for m in result["matches"]] == [
            doubled,
            "y.md",
            single,
        ]
        assert result["matches"][0]["id"] == doubled
    assert miss.result_summary == json.dumps(cached)[:1000]
    for record in (miss, hit):
        assert _extract_source_refs([record]) == ["lantern.md", "y.md"]
        assert [m["source_ref"] for m in record.recall_matches or []] == [
            "lantern.md",
            "y.md",
            "lantern.md",
        ]


@pytest.mark.asyncio
async def test_a_failed_sidecar_still_prints_the_callers_short_ids(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Six matches, as long as the failure marker. Neuter: join any non-``None``
    sidecar -> the trailer refs fault and print the physical ids -> RED."""

    def boom(*_: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(handlers, "_sidecar_entry", boom)
    serve(monkeypatch, *(_bare(f"{CALLER}__n{i}", owner=CALLER) for i in range(6)))

    record = await run("recall_semantic", CALLER)

    assert record.recall_matches is None
    assert record.source_refs == [f"n{i}" for i in range(6)]
    assert not [r for r in caplog.records if "trailer source refs" in r.getMessage()]


@pytest.mark.asyncio
async def test_a_fault_in_the_trailer_refs_is_logged_and_never_fails_the_call(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Neuter: drop the guard -> the recall raises -> RED."""

    def boom(*_: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("audittrace.routes._recall_capture._short_ref", boom)
    serve(monkeypatch, _bare(f"{CALLER}__n", owner=CALLER))

    record = await run("recall_semantic", CALLER)

    assert record.error is None
    assert record.source_refs == [f"{CALLER}__n"]
    assert record.recall_matches is None
    logged = [r for r in caplog.records if "trailer source refs" in r.getMessage()]
    assert len(logged) == 1 and logged[0].exc_info
