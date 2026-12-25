"""CONSOLE-AUDIT-EVIDENCE WU-B: what a recall consulted is stored on its audit row.

Acceptance rows A1-A8 of ADDENDUM A9 (A9 real-Postgres and A10 live in
``test_evidence_rls_postgres.py``). The handlers, the loop, the route and the flush are
the real ones; only the model server, and where named the semantic service, are fakes.
Each test names the neuter that turns it RED.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import fakeredis
import pytest
from langchain_core.documents import Document
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from sqlalchemy import select, text

import audittrace.tools.memory_handlers as handlers
import tests.test_corpus_publish_recall_e2e as corpus
from audittrace import config
from audittrace.db.factory import MockChromaDBFactory
from audittrace.db.models import ToolCall as ToolCallRow
from audittrace.dependencies import create_test_container, get_postgres_factory
from audittrace.identity import SENTINEL_SUBJECT, UserContext, sentinel_user_context
from audittrace.routes import _memory_tool_loop as loop_module
from audittrace.routes._memory_tool_loop import (
    _UNTRUSTED_DATA_PREFIX,
    PendingToolCall,
    _execute_memory_tool,
)
from audittrace.routes._sources_trailer import (
    SOURCES_TRAILER_LABEL,
    _extract_source_refs,
)
from audittrace.routes.chat import _flush_pending_tool_calls
from audittrace.services.async_persist import (
    deserialise_record,
    reconstruct_pending_tool_calls,
    serialise_record,
)
from audittrace.services.semantic import SearchPage
from audittrace.tools import (
    MEMORY_TOOL_REGISTRY,
    get_tool_by_name,
    invoke_tool,
    reset_registry_for_tests,
)
from audittrace.tools.cache import (
    ToolResultCache,
    reset_tool_result_cache,
    set_tool_result_cache,
)
from tests._evidence_rig import FIXTURE_V3, get, load, row_from_fixture, seed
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

V3 = load(FIXTURE_V3)
ALICE = V3["interaction"]["user_id"]
BOB = "00000000-0000-4000-8000-0000000000ff"
MID = V3["interaction"]["client_message_id"]
RECALL_TOOLS = ("recall_semantic", "recall_decisions", "recall_skills")
LOOP_LOGGER = "audittrace.routes._recall_capture"
STORED_KEYS = {
    "id",
    "source_ref",
    "sha256",
    "distance",
    "collection",
    "tier",
    "owner_is_caller",
}
RESULT_KEYS = {"id", "source_ref", "sha256", "distance", "title", "snippet", "source"}


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    reset_registry_for_tests()
    importlib.reload(handlers)
    yield
    reset_registry_for_tests()
    importlib.reload(handlers)


@pytest.fixture
def cache() -> Iterator[ToolResultCache]:
    instance = ToolResultCache(
        fakeredis.FakeRedis(decode_responses=True), default_ttl_seconds=900
    )
    set_tool_result_cache(instance)
    yield instance
    reset_tool_result_cache()


@pytest.fixture(autouse=True)
def _no_corpus_status(_registry: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_: Any) -> None:
        return None

    monkeypatch.setattr(handlers, "_maybe_corpus_status", none)


def user(sub: str) -> UserContext:
    return replace(sentinel_user_context(), user_id=sub)


def doc(
    name: str,
    *,
    owner: str | None = ALICE,
    tier: str = "private",
    chunk_id: str | None = "auto",
    distance: float = 0.25,
    collection: str = "audittrace",
) -> Document:
    metadata: dict[str, Any] = {
        "file": name,
        "source": name,
        "tier": tier,
        "distance": distance,
        "collection": collection,
        "document_sha256": "a" * 64,
    }
    if owner is not None:
        metadata["user_id"] = owner
    if chunk_id is not None:
        metadata["chunk_id"] = f"chunk-{name}" if chunk_id == "auto" else chunk_id
    return Document(page_content=f"text of {name}", metadata=metadata)


class FakeSemantic:
    """Returns the documents registered for the CALLER (``None`` = anyone)."""

    def __init__(self, docs: dict[str | None, list[Document]]) -> None:
        self.docs = docs

    async def search_page(
        self, user_context: UserContext, query: str, **kwargs: Any
    ) -> SearchPage:
        found = self.docs.get(user_context.user_id, self.docs.get(None, []))
        return SearchPage(
            matches=found,
            total=len(found),
            limit=len(found) or 1,
            offset=0,
            sort="relevance",
            order="asc",
            has_more=False,
        )


def serve(monkeypatch: pytest.MonkeyPatch, *docs: Document) -> None:
    fake = FakeSemantic({None: list(docs)})
    monkeypatch.setattr(handlers, "get_semantic_service", lambda: fake)


def cacheable(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    tool = get_tool_by_name(name)
    assert tool is not None
    monkeypatch.setitem(MEMORY_TOOL_REGISTRY, name, replace(tool, cacheable=True))


async def run(
    name: str,
    caller: str = ALICE,
    *,
    args: dict[str, Any] | None = None,
    messages: list[dict[str, Any]] | None = None,
) -> PendingToolCall:
    pending: list[PendingToolCall] = []
    await _execute_memory_tool(
        tc={
            "id": "call-1",
            "function": {
                "name": name,
                "arguments": json.dumps({"query": "q"} if args is None else args),
            },
        },
        user_context=user(caller),
        session_id="s-1",
        messages=[] if messages is None else messages,
        pending=pending,
    )
    return pending[0]


def tiers(record: PendingToolCall) -> list[tuple[Any, Any]]:
    assert record.recall_matches is not None
    return [(m["tier"], m["owner_is_caller"]) for m in record.recall_matches]


# ──────────────────── A1 / A2: through the real /v1 route ────────────────────


@contextmanager
def chat_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> Iterator[None]:
    config.get_settings.cache_clear()
    monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", mode)
    monkeypatch.setenv("AUDITTRACE_RESPONSE_SOURCES", "trailer")
    try:
        yield
    finally:
        config.get_settings.cache_clear()


def seed_decisions(container: Any, *names: str) -> None:
    store = container._instances["semantic"]._docs.setdefault("decisions", [])
    for name in names:
        store.append(
            Document(
                page_content=f"note about the lantern room in {name}",
                metadata={
                    "source": name,
                    "collection": "decisions",
                    "user_id": SENTINEL_SUBJECT,
                    "tier": "private",
                },
            )
        )


def chat_response(client: Any, *, stream: bool) -> Any:
    """One recall turn then the answer."""
    args = '{"query": "lantern room"}'
    fake: Any
    if stream:
        fake = _SequencedStreamClient(
            [
                _sse_tool_call_lines("recall_decisions", args),
                _sse_content_lines(["Forty ", "two."]),
            ]
        )
    else:
        fake = _SequencedClient(
            [
                _tools_mode_tool_call_response("recall_decisions", args),
                _tools_mode_response_text("Forty two."),
            ]
        )
    with _patch_tool_loop_client(fake), _patch_async_client(fake):
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "qwen3.5-35b",
                "messages": [{"role": "user", "content": "lantern room?"}],
                "stream": stream,
            },
        )
    assert response.status_code == 200, response.text
    return response


def chat(client: Any, *, stream: bool) -> str:
    """The content the console sees."""
    response = chat_response(client, stream=stream)
    if not stream:
        return str(response.json()["choices"][0]["message"]["content"])
    return "".join(
        c["choices"][0]["delta"].get("content", "")
        for c in _parse_sse_deltas(response.content.decode())
        if c.get("choices") and c["choices"][0].get("delta")
    )


async def tool_rows() -> list[ToolCallRow]:
    session_factory = get_postgres_factory().get_session_factory()
    async with session_factory() as db:
        return list((await db.execute(select(ToolCallRow))).scalars().all())


def trailer_refs(content: str) -> list[str]:
    tail = content.split(f"**{SOURCES_TRAILER_LABEL}**\n", 1)[1]
    return [line.removeprefix("- ") for line in tail.strip().splitlines()]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
async def test_a_chat_turn_records_exactly_the_trailers_sources(
    client: Any,
    test_container: Any,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """A1 (miss, both transports) + A2. Neuters: remove the miss-branch capture;
    drop one stored match -> RED."""
    seed_decisions(test_container, "lantern.md", "room.md")
    with chat_mode(monkeypatch, "tools"):
        content = chat(client, stream=stream)
    rows = await tool_rows()
    assert [r.tool_name for r in rows] == ["recall_decisions"]
    matches = rows[0].recall_matches
    assert matches is not None
    assert list(dict.fromkeys(m["source_ref"] for m in matches)) == trailer_refs(
        content
    )
    assert sorted(trailer_refs(content)) == ["lantern.md", "room.md"]
    assert [(m["tier"], m["owner_is_caller"]) for m in matches] == [
        ("private", True)
    ] * 2
    assert rows[0].recall_matches_truncated is False


@pytest.mark.asyncio
async def test_inject_mode_records_nothing(
    client: Any, test_container: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A1 (inject): no tool loop, so no tool row and nothing to claim."""
    seed_decisions(test_container, "lantern.md")
    fake = _SequencedClient([_tools_mode_response_text("Forty two.")])
    with chat_mode(monkeypatch, "inject"):
        with _patch_tool_loop_client(fake), _patch_async_client(fake):
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "qwen3.5-35b",
                    "messages": [{"role": "user", "content": "lantern room?"}],
                },
            )
    assert response.status_code == 200
    assert await tool_rows() == []


# ─────────────────────── A2: both capture sites ───────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECALL_TOOLS)
@pytest.mark.parametrize("hit", [False, True], ids=["miss", "hit"])
async def test_stored_source_refs_equal_the_trailers(
    monkeypatch: pytest.MonkeyPatch, cache: ToolResultCache, name: str, hit: bool
) -> None:
    """Neuters: capture from ``result_summary`` (cut at 1000 chars); drop either
    capture site; drop one match -> RED."""
    cacheable(monkeypatch, name)
    names = [f"ADR-{n:03d}.md" for n in range(29)] + ["ADR-000.md"]
    serve(monkeypatch, *(doc(n) for n in names))
    record = await run(name)
    if hit:
        record = await run(name)
        assert record.result_summary is not None
        assert record.result_summary.startswith('{"cache_hit": true')
    assert record.result_summary is not None and len(record.result_summary) == 1000
    assert record.recall_matches is not None
    assert [m["source_ref"] for m in record.recall_matches] == names
    assert list(
        dict.fromkeys(m["source_ref"] for m in record.recall_matches)
    ) == _extract_source_refs([record])
    assert record.recall_matches_truncated is False


# ─────────────────────────── A3: identity fields ───────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "collection"),
    [
        ("recall_semantic", "ai_papers"),
        ("recall_decisions", "decisions"),
        ("recall_skills", "skills"),
    ],
)
async def test_each_stored_match_carries_exactly_the_contract_fields(
    monkeypatch: pytest.MonkeyPatch, name: str, collection: str
) -> None:
    """Neuters: drop a field, add ``user_id``, take ``collection`` from the
    filename -> RED."""
    serve(monkeypatch, doc("note.md", collection=collection, distance=0.125))
    record = await run(name)
    assert record.recall_matches == [
        {
            "id": "chunk-note.md",
            "source_ref": "note.md",
            "sha256": "a" * 64,
            "distance": 0.125,
            "collection": collection,
            "tier": "private",
            "owner_is_caller": True,
        }
    ]


@pytest.mark.asyncio
async def test_an_empty_recall_is_captured_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neuter: coalesce ``[]`` to ``None`` -> RED."""
    serve(monkeypatch)
    record = await run("recall_semantic")
    assert (record.recall_matches, record.recall_matches_truncated) == ([], False)


@pytest.mark.asyncio
async def test_errored_and_non_recall_calls_are_not_captured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1 (error): raised, returned, unknown, denied and non-recall calls are
    ``null`` beside a captured control. Neuter: coalesce to ``[]`` -> RED."""
    serve(monkeypatch, doc("note.md"))
    control = await run("recall_semantic")
    assert control.recall_matches

    class Sessions:
        async def load_sessions(self, *_: Any) -> list[dict[str, Any]]:
            return [{"id": "s-0", "summary": "earlier", "date": "2026-01-01"}]

    monkeypatch.setattr(handlers, "get_conversational_service", Sessions)
    returned = await run("recall_semantic", args={})
    unknown = await run("no_such_tool")
    sessions = await run("recall_recent_sessions", args={"project": "p"})
    assert returned.error is not None and sessions.error is None

    class Broken:
        async def search_page(self, *_: Any, **__: Any) -> SearchPage:
            raise RuntimeError("store down")

    monkeypatch.setattr(handlers, "get_semantic_service", Broken)
    raised = await run("recall_semantic")
    assert raised.error == "RuntimeError"
    for record in (returned, unknown, sessions, raised):
        assert (record.recall_matches, record.recall_matches_truncated) == (None, None)


@pytest.mark.asyncio
async def test_an_errored_cache_entry_is_not_captured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def errored(*_: Any) -> tuple[dict[str, Any], bool]:
        return {"error": "Boom"}, True

    monkeypatch.setattr(loop_module, "invoke_tool", errored)
    record = await run("recall_semantic")
    assert (record.recall_matches, record.recall_matches_truncated) == (None, None)


# ─────────────────────────────── A5: limits ───────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "kept", "flag"), [(50, 50, False), (51, 50, True)])
async def test_matches_are_bounded_and_flagged(
    monkeypatch: pytest.MonkeyPatch, count: int, kept: int, flag: bool
) -> None:
    """Neuters: change the cap; set the flag with ``>=`` -> RED."""
    serve(monkeypatch, *(doc(f"d{n}.md") for n in range(count)))
    record = await run("recall_semantic")
    assert record.recall_matches is not None
    assert len(record.recall_matches) == kept
    assert record.recall_matches[-1]["source_ref"] == f"d{kept - 1}.md"
    assert record.recall_matches_truncated is flag


# ────────────────────────────── A4: tier truth ──────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECALL_TOOLS)
async def test_tier_and_ownership_grid(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Neuters: flip the owner comparison; emit the owner id in a match; default
    the tier to ``corpus`` -> RED."""
    serve(
        monkeypatch,
        doc("mine.md", owner=ALICE, tier="private"),
        doc("shared.md", owner=BOB, tier="corpus"),
        doc("theirs.md", owner=BOB, tier="private"),
        doc("unowned.md", owner=None, tier="corpus"),
    )
    record = await run(name)
    assert tiers(record) == [
        ("private", True),
        ("corpus", False),
        ("private", False),
        ("corpus", False),
    ]
    assert record.recall_matches is not None
    assert all(set(m) == STORED_KEYS for m in record.recall_matches)
    stored = json.dumps(record.recall_matches)
    assert BOB not in stored and ALICE not in stored


@pytest.mark.asyncio
async def test_tier_truth_on_real_chroma_metadata(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The REAL index route writes and the REAL ``ChromaSemanticService`` reads: a
    note a curator published, and the caller's own private note.
    Neuter: flip the owner comparison -> RED."""
    embed = corpus.AsyncMock(
        side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]
    )
    monkeypatch.setattr("audittrace.routes.memory.embed_via_nomic", embed)
    monkeypatch.setattr("audittrace.services.semantic.embed_via_nomic", embed)
    chroma = await MockChromaDBFactory().get_client()
    await corpus._publish(client, chroma)

    caller = "0b0cdd4d-reader"
    own_key = f"{caller}/episodic/own-note.md"
    with monkeypatch.context() as patched:
        patched.setattr(corpus, "CURATOR", caller)
        with corpus._curator(
            chroma,
            own_key,
            b"# Own\n\nMy Lantern Room note.\n",
            "memory:episodic:write",
        ):
            assert corpus._post_index(client, own_key).status_code == 200

    container = create_test_container()
    container._instances["semantic"] = corpus._service(chroma)
    with corpus.patch.object(corpus.dependencies, "container", container):
        record = await run("recall_semantic", caller, args={"query": "Lantern Room"})
    assert record.recall_matches is not None
    by_tier = sorted((m["tier"], m["owner_is_caller"]) for m in record.recall_matches)
    assert by_tier == [("corpus", False), ("private", True)]
    assert corpus.CURATOR not in json.dumps(record.recall_matches)


@pytest.mark.asyncio
async def test_a_cache_hit_has_no_tier_and_no_ownership(
    monkeypatch: pytest.MonkeyPatch, cache: ToolResultCache
) -> None:
    """A1 (cache hit). Neuters: remove the hit-branch capture; reuse the previous
    call's sidecar on a hit -> RED."""
    cacheable(monkeypatch, "recall_semantic")
    serve(monkeypatch, doc("mine.md"), doc("shared.md", owner=BOB, tier="corpus"))
    assert tiers(await run("recall_semantic")) == [
        ("private", True),
        ("corpus", False),
    ]
    handlers.publish_match_sidecar(
        [
            {"id": "chunk-mine.md", "tier": "private", "owner_is_caller": True},
            {"id": "chunk-shared.md", "tier": "corpus", "owner_is_caller": False},
        ]
    )
    assert tiers(await run("recall_semantic")) == [(None, None), (None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        lambda entries: entries[::-1],
        lambda entries: entries[:-1],
        lambda entries: [*entries, entries[0]],
        lambda entries: [{**entries[0], "id": "other"}, *entries[1:]],
    ],
    ids=["reordered", "shorter", "longer", "one-id-differs"],
)
async def test_any_join_mismatch_nulls_every_match(
    monkeypatch: pytest.MonkeyPatch, damage: Any
) -> None:
    """Neuters: skip the per-index id check, or the length check -> RED."""
    serve(monkeypatch, doc("a.md"), doc("b.md", owner=BOB, tier="corpus"))
    publish = handlers.publish_match_sidecar
    monkeypatch.setattr(
        handlers, "publish_match_sidecar", lambda entries: publish(damage(entries))
    )
    record = await run("recall_semantic")
    assert tiers(record) == [(None, None), (None, None)]
    assert record.recall_matches is not None
    assert [m["source_ref"] for m in record.recall_matches] == ["a.md", "b.md"]


@pytest.mark.asyncio
async def test_two_matches_sharing_an_id_keep_their_own_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk-less match's id is its source pointer, so two can collide.
    Neuter: join by ``id`` instead of by position -> RED."""
    serve(
        monkeypatch,
        doc("same.md", owner=ALICE, tier="private", chunk_id=None),
        doc("same.md", owner=BOB, tier="corpus", chunk_id=None),
    )
    record = await run("recall_semantic")
    assert record.recall_matches is not None
    assert [m["id"] for m in record.recall_matches] == ["same.md", "same.md"]
    assert tiers(record) == [("private", True), ("corpus", False)]


# ───────────────────────────── A6: failure handling ─────────────────────────────


def _fail_on_second_call(function: Any) -> Any:
    calls: list[int] = []

    def wrapper(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("injected capture fault")
        return function(*args)

    return wrapper


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "logger_name"),
    [
        ("audittrace.routes._recall_capture._stored_match", LOOP_LOGGER),
        (
            "audittrace.tools.memory_handlers._sidecar_entry",
            "audittrace.tools.memory_handlers",
        ),
    ],
    ids=["building-the-list", "reading-match-metadata"],
)
async def test_a_capture_fault_leaves_null_and_logs_once_with_the_stack(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    target: str,
    logger_name: str,
) -> None:
    """The turn goes on, nothing partial is stored. Neuters: swallow without
    logging; store what was built before the fault -> RED."""
    serve(monkeypatch, doc("a.md"), doc("b.md"))
    module_name, attribute = target.rsplit(".", 1)
    module = importlib.import_module(module_name)
    monkeypatch.setattr(
        module, attribute, _fail_on_second_call(getattr(module, attribute))
    )
    messages: list[dict[str, Any]] = []
    with caplog.at_level(logging.ERROR, logger=logger_name):
        record = await run("recall_semantic", messages=messages)
    assert (record.recall_matches, record.recall_matches_truncated) == (None, None)
    assert record.error is None
    assert record.source_refs == ["a.md", "b.md"]
    assert '"a.md"' in messages[0]["content"] and '"b.md"' in messages[0]["content"]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.name for r in errors] == [logger_name]
    assert errors[0].exc_info is not None
    assert "injected capture fault" in str(errors[0].exc_info[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
async def test_a_capture_fault_never_fails_the_chat_turn(
    client: Any,
    test_container: Any,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """Neuter: let the fault out of ``capture_recall_matches`` -> RED."""

    def boom(*_: Any) -> None:
        raise RuntimeError("injected capture fault")

    monkeypatch.setattr("audittrace.routes._recall_capture._stored_match", boom)
    seed_decisions(test_container, "lantern.md")
    with chat_mode(monkeypatch, "tools"):
        content = chat(client, stream=stream)
    assert "Forty two." in content and trailer_refs(content) == ["lantern.md"]
    rows = await tool_rows()
    assert [(r.recall_matches, r.error) for r in rows] == [(None, None)]


# ─────────────────────── A7: concurrency and reset ───────────────────────


def test_consume_returns_and_clears() -> None:
    """Neuter: ``consume`` without the rebind -> RED."""
    handlers.publish_match_sidecar([{"id": "x"}])
    assert handlers.consume_match_sidecar() == [{"id": "x"}]
    assert handlers.consume_match_sidecar() is None


@pytest.mark.asyncio
async def test_invoke_tool_resets_the_sidecar_before_dispatch() -> None:
    """A caller that publishes without consuming (MCP bridge) leaves a value behind.
    Neuter: remove the reset in ``invoke_tool`` -> RED."""
    handlers.publish_match_sidecar([{"id": "stale"}])
    tool = get_tool_by_name("recall_recent_sessions")
    assert tool is not None
    await invoke_tool(user(ALICE), tool, {}, "s-1")
    assert handlers.consume_match_sidecar() is None


@pytest.mark.asyncio
async def test_sidecar_isolated_across_concurrent_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both handlers publish before either loop consumes (the barrier sits after the
    publish). Neuters: in-place append on a shared default; a module-level list
    -> RED."""
    fake = FakeSemantic(
        {
            ALICE: [doc("a.md", owner=ALICE, tier="private")],
            BOB: [doc("b.md", owner=ALICE, tier="corpus")],
        }
    )
    monkeypatch.setattr(handlers, "get_semantic_service", lambda: fake)
    barrier = asyncio.Barrier(2)

    async def meet(*_: Any) -> None:
        await barrier.wait()

    monkeypatch.setattr(handlers, "_maybe_corpus_status", meet)
    first, second = await asyncio.gather(
        run("recall_semantic", ALICE), run("recall_semantic", BOB)
    )
    assert tiers(first) == [("private", True)]
    assert tiers(second) == [("corpus", False)]


# ──────────────────────── A8: nothing else changes ────────────────────────


def _capture_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "publish_match_sidecar", lambda entries: None)
    monkeypatch.setattr(loop_module, "capture_recall_matches", lambda *_: (None, None))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECALL_TOOLS)
async def test_message_cache_span_and_summary_are_unchanged_by_capture(
    monkeypatch: pytest.MonkeyPatch, cache: ToolResultCache, name: str
) -> None:
    """Neuters: put ``tier`` into the result dict, mutate the tool message, or set a
    span attribute from the capture -> RED."""
    cacheable(monkeypatch, name)
    serve(monkeypatch, doc("shared.md", owner=BOB, tier="corpus"))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(loop_module, "_tracer", provider.get_tracer("test"))
    redis = cache._redis

    async def observe() -> tuple[str, list[str], dict[str, Any], PendingToolCall]:
        redis.flushall()
        exporter.clear()
        messages: list[dict[str, Any]] = []
        record = await run(name, messages=messages)
        (span,) = exporter.get_finished_spans()
        attributes = dict(span.attributes or {})
        attributes.pop("sovereign.tool.duration_ms")
        cached = [redis.get(key) for key in redis.keys("*")]
        return messages[0]["content"], cached, attributes, record

    content, cached, attributes, record = await observe()
    assert record.recall_matches
    _capture_off(monkeypatch)
    bare_content, bare_cached, bare_attributes, bare = await observe()
    assert bare.recall_matches is None
    assert content == bare_content
    assert cached == bare_cached and len(cached) == 1
    assert attributes == bare_attributes

    assert content.startswith(_UNTRUSTED_DATA_PREFIX)
    result = json.loads(content[len(_UNTRUSTED_DATA_PREFIX) :])
    assert [set(m) for m in result["matches"]] == [RESULT_KEYS]
    assert json.loads(cached[0]) == result
    assert record.result_summary == json.dumps(result)[:1000]


def _wire(body: bytes) -> bytes:
    """The response bytes, minus the per-request id and clock of the stream."""
    return re.sub(rb'"(id|created)": ?("[^"]*"|\d+)', rb'"\1":0', body)


@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
def test_the_chat_response_is_unchanged_by_capture(
    client: Any,
    test_container: Any,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    seed_decisions(test_container, "lantern.md")
    with chat_mode(monkeypatch, "tools"):
        with_capture = chat_response(client, stream=stream)
        _capture_off(monkeypatch)
        without = chat_response(client, stream=stream)
    assert b"lantern.md" in with_capture.content
    assert _wire(with_capture.content) == _wire(without.content)


# ───────────────────── G22 and the persisted rows ─────────────────────


@pytest.mark.asyncio
async def test_recall_matches_async_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neuter: drop either field from the stream payload -> RED."""
    serve(monkeypatch, *(doc(f"d{n}.md", distance=n / 100) for n in range(51)))
    record = await run("recall_semantic")
    assert record.recall_matches_truncated is True
    bare = replace(record, recall_matches=None, recall_matches_truncated=None)
    entry = serialise_record(kwargs={}, pending_tool_calls=[record, bare])
    _, tool_calls, _ = deserialise_record(entry)
    rebuilt = reconstruct_pending_tool_calls(tool_calls)
    assert rebuilt == [record, bare]
    assert json.dumps(rebuilt[0].recall_matches) == json.dumps(record.recall_matches)


async def _column_nulls() -> list[tuple[str, bool, bool]]:
    session_factory = get_postgres_factory().get_session_factory()
    async with session_factory() as db:
        rows = await db.execute(
            text(
                "SELECT tool_name, recall_matches IS NULL, "
                "recall_matches_truncated IS NULL FROM tool_calls ORDER BY tool_name"
            )
        )
        return [(name, bool(a), bool(b)) for name, a, b in rows.all()]


async def _persisted(*names: str) -> list[PendingToolCall]:
    records = [await run(name) for name in names]
    await seed(row_from_fixture(V3))
    await _flush_pending_tool_calls(records, V3["interaction"]["id"])
    return records


@pytest.mark.asyncio
async def test_not_captured_is_sql_null_in_both_columns(
    monkeypatch: pytest.MonkeyPatch, client: Any
) -> None:
    """A5 (NULL list iff NULL flag). Neuter: let the JSON column store ``'null'``
    -> RED."""
    serve(monkeypatch)
    await _persisted("recall_semantic", "recall_recent_sessions")
    assert await _column_nulls() == [
        ("recall_recent_sessions", True, True),
        ("recall_semantic", False, False),
    ]


@pytest.mark.asyncio
async def test_persisted_sources_are_served_by_both_read_apis(
    monkeypatch: pytest.MonkeyPatch, client: Any, cache: ToolResultCache
) -> None:
    """A3 (no owner id anywhere) + the cache-hit basis. Neuters: drop the two
    columns from the flush; drop the keys from the tool-calls row; drop the
    cache-hit basis; add ``user_id`` to a match -> RED."""
    cacheable(monkeypatch, "recall_decisions")
    serve(
        monkeypatch,
        doc("lantern.md", owner=BOB, tier="corpus"),
        doc("own.md", owner=ALICE, tier="private"),
    )
    miss, hit = await _persisted("recall_decisions", "recall_decisions")

    response = get(client, f"/evidence/messages/{MID}", ALICE)
    body = response.json()
    assert body["sources"]["status"] == "recorded"
    seen = [
        (
            item["source_ref"],
            item["visibility"]["tier"],
            item["visibility"]["owner_is_caller"],
            item["visibility"]["basis"],
        )
        for item in body["sources"]["items"]
    ]
    assert sorted(seen, key=str) == sorted(
        [
            ("lantern.md", "corpus", False, "recall-metadata:tier"),
            ("own.md", "private", True, "recall-metadata:tier"),
            ("lantern.md", None, None, "unavailable:cache-hit"),
            ("own.md", None, None, "unavailable:cache-hit"),
        ],
        key=str,
    )
    assert BOB not in response.text

    listed = get(client, f"/interactions/{V3['interaction']['id']}/tool-calls", ALICE)
    assert BOB not in listed.text
    rows = listed.json()["tool_calls"]
    assert sorted((r["recall_matches"] for r in rows), key=json.dumps) == sorted(
        [miss.recall_matches, hit.recall_matches], key=json.dumps
    )
    assert [r["recall_matches_truncated"] for r in rows] == [False, False]
