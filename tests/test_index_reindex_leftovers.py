"""#508 round 7: a re-index leaves nothing of an earlier, different one behind.

Two leftovers of the round 6 advisories:

* A1a: the markdown writer sets ``skill`` only for a procedural ``SKILL-*.md``
  and the chunk id does not include the category, so a later non-SKILL write of
  the same id inherited it (ChromaDB upsert MERGES metadata).
* A1b: the PDF writer had no tail removal, so re-indexing (or re-publishing) a
  PDF with fewer pages or chunks left the old ones, published or not.

Falsifiable: drop the ``skill`` clear, the tail drop, or one of the row
filters that keep the drop to the chunks of that one document (category, derived
id, private ownership, the corpus tier filter), and the named tests fail. The
``source_key`` query only narrows the read: the derived id already contains the
``source_key``, so no test can tell it apart.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from audittrace.db.factory import MockChromaDBFactory
from audittrace.routes.memory import _doc_id, _index_md_objects, _index_pdf_objects
from audittrace.services.memory_manifest import ManifestAuthorizationError
from tests.test_corpus_publish_recall_e2e import (  # noqa: F401
    CURATOR,
    _curator,
    _fresh_registry_with_handlers,
    _mock_nomic_embed,
    _post_index,
    _search_tiers,
    _service,
    _user,
)

PDF_COLLECTION = "ai_research_papers"
CURATOR_SCOPE = "memory:episodic:write memory:corpus:ai_research_papers:write"


def _minio(data: bytes) -> MagicMock:
    response = MagicMock()
    response.read.return_value = data
    response.__enter__.return_value = response
    minio = MagicMock()
    minio.get_object.return_value = response
    minio.stat_object.return_value = SimpleNamespace(size=len(data))
    return minio


def _pdf(*pages: str) -> bytes:
    """One PDF page per string; ``""`` is a blank page."""
    with pymupdf.open() as doc:
        for text in pages:
            page = doc.new_page()
            if text:
                left = page.insert_textbox(
                    pymupdf.Rect(36, 36, 560, 800), text, fontsize=6
                )
                assert left >= 0, "text did not fit on the page"
        return doc.tobytes()


def _words(tag: str, count: int) -> str:
    return " ".join(f"{tag}{n}" for n in range(count))


async def _index_pdf(
    col: Any,
    key: str,
    data: bytes,
    *,
    user_id: str = CURATOR,
    tier: str = "corpus",
    publishing: bool = False,
    manifest: Any = None,
    dry_run: bool = False,
) -> int:
    layer = "procedural" if key.startswith("procedural/") else "episodic"
    user = replace(_user(user_id), scopes=("memory:corpus:ai_research_papers:write",))
    return await _index_pdf_objects(
        col,
        _minio(data),
        "memory-shared",
        [{"key": key, "filename": key.rsplit("/", 1)[-1]}],
        PDF_COLLECTION,
        category=layer,
        layer_prefix=f"{layer}/",
        user_id=user_id,
        ingestion_ts_ms=1,
        user=user,
        manifest_service=manifest,
        dry_run=dry_run,
        tier=tier,
        publishing=publishing,
        caller_can_write_shared=True,
    )


async def _rows(col: Any) -> dict[str, tuple[str, dict[str, Any]]]:
    got = await col.get()
    return {
        i: (d, m)
        for i, d, m in zip(got["ids"], got["documents"], got["metadatas"], strict=True)
    }


async def _collection() -> Any:
    chroma = await MockChromaDBFactory().get_client()
    return await chroma.get_or_create_collection(name=f"{PDF_COLLECTION}_v2")


@pytest.fixture(autouse=True)
def _audit() -> Any:
    with patch(
        "audittrace.routes.memory_fold_tail.emit_memory_audit_event",
        new=AsyncMock(),
    ) as emit:
        yield emit


# -- A1a: the md writer's ``skill`` key --------------------------------------


@pytest.mark.parametrize("tier", ["corpus", "private"])
async def test_a_non_skill_write_of_the_same_id_does_not_inherit_skill(
    tier: str,
) -> None:
    chroma = await MockChromaDBFactory().get_client()
    col = await chroma.get_or_create_collection(name="semantic_v2")
    seen: list[dict[str, tuple[str, dict[str, Any]]]] = []
    for category in ("procedural", "episodic"):
        await _index_md_objects(
            col,
            _minio(b"# Lantern\n\nThe Lantern Room seats forty guests.\n"),
            "memory-shared",
            [{"key": f"{category}/SKILL-lantern.md", "filename": "SKILL-lantern.md"}],
            "semantic",
            category=category,
            user_id=CURATOR,
            tier=tier,
            user=_user(CURATOR),
            caller_can_write_shared=True,
        )
        seen.append(await _rows(col))
    skill, plain = seen
    # non-vacuous: the same ids, which held the key.
    assert skill and skill.keys() == plain.keys()
    assert all(m["skill"] == "lantern" for _, m in skill.values())
    assert all(m["category"] == "episodic" for _, m in plain.values())
    assert all("skill" not in m for _, m in plain.values())


# -- A1b: the PDF writer's stale tail ----------------------------------------


@pytest.mark.parametrize(
    ("tier", "publishing"),
    [("corpus", True), ("corpus", False), ("private", False)],
)
async def test_a_shorter_pdf_reindex_leaves_no_old_chunk(
    tier: str, publishing: bool, _audit: AsyncMock
) -> None:
    col = await _collection()
    long = _pdf(_words("old", 500), _words("second", 40), _words("third", 40))
    await _index_pdf(col, "episodic/other.pdf", long, tier=tier, publishing=publishing)
    other = await _rows(col)
    first_count = await _index_pdf(
        col, "episodic/memo.pdf", long, tier=tier, publishing=publishing
    )
    # non-vacuous: several pages AND several chunks on page 1.
    assert first_count >= 4
    before = await _rows(col)
    _audit.assert_not_awaited()

    kept = await _index_pdf(
        col,
        "episodic/memo.pdf",
        _pdf("new short text"),
        tier=tier,
        publishing=publishing,
    )

    assert kept == 1
    after = await _rows(col)
    mine = {i: r for i, r in after.items() if i not in other}
    assert [d for d, _ in mine.values()] == ["new short text"]
    # another document's chunks are untouched.
    assert {i: after[i] for i in other} == other
    assert [c.kwargs["detail_extra"]["state"] for c in _audit.await_args_list] == [
        "removing",
        "removed",
    ]
    assert _audit.await_args.kwargs["op"] == "delete"
    assert _audit.await_args.kwargs["detail_extra"]["removed"] == (
        len(before) - len(other) - 1
    )


async def test_a_reindex_that_yields_no_chunk_removes_them_all() -> None:
    col = await _collection()
    await _index_pdf(col, "episodic/memo.pdf", _pdf("alpha", "beta"))
    assert len(await _rows(col)) == 2
    assert await _index_pdf(col, "episodic/memo.pdf", _pdf("")) == 0
    assert await _rows(col) == {}


async def test_a_dry_run_removes_nothing() -> None:
    col = await _collection()
    await _index_pdf(col, "episodic/memo.pdf", _pdf("alpha", "beta"))
    before = await _rows(col)
    await _index_pdf(col, "episodic/memo.pdf", _pdf("gamma"), dry_run=True)
    assert await _rows(col) == before


async def test_a_refused_pdf_removes_nothing() -> None:
    col = await _collection()
    await _index_pdf(col, "episodic/memo.pdf", _pdf("alpha", "beta"))
    before = await _rows(col)
    assert await _index_pdf(col, "episodic/memo.pdf", b"not a pdf") == 0
    assert await _rows(col) == before


async def test_a_private_reindex_never_removes_another_users_chunks() -> None:
    col = await _collection()
    two = _pdf("alpha", "beta")
    await _index_pdf(col, "episodic/memo.pdf", two, user_id="bob", tier="private")
    bob = await _rows(col)
    await _index_pdf(col, "episodic/memo.pdf", two, user_id="alice", tier="private")
    await _index_pdf(
        col, "episodic/memo.pdf", _pdf("gamma"), user_id="alice", tier="private"
    )
    after = await _rows(col)
    assert len(bob) == 2
    assert {i: after[i] for i in bob} == bob
    assert sorted(d for i, (d, _) in after.items() if i not in bob) == ["gamma"]


async def test_a_corpus_reindex_never_removes_a_private_chunk() -> None:
    col = await _collection()
    two = _pdf("alpha", "beta")
    await _index_pdf(col, "episodic/memo.pdf", two, user_id="alice", tier="private")
    alice = await _rows(col)
    await _index_pdf(col, "episodic/memo.pdf", two)
    await _index_pdf(col, "episodic/memo.pdf", _pdf("gamma"))
    after = await _rows(col)
    assert {i: after[i] for i in alice} == alice
    assert sorted(d for i, (d, _) in after.items() if i not in alice) == ["gamma"]


async def _legacy_row_of_the_curator(col: Any) -> str:
    """A bare row (corpus id form) on page 2 that is stamped private."""
    return await _legacy_row(col, 2, user_id=CURATOR, tier="private")


async def test_a_corpus_reindex_never_removes_a_bare_private_row() -> None:
    """#508 r8 (r7 F2): only the tier stamp keeps a corpus re-index off a bare
    row that is private."""
    col = await _collection()
    private = await _legacy_row_of_the_curator(col)
    await _index_pdf(col, "episodic/memo.pdf", _pdf("gamma"))
    assert private in await _rows(col)


async def _legacy_row(
    col: Any, id_page: int, *, user_id: str, tier: str, **extra: Any
) -> str:
    """A pre-LC-9 row: the PDF writer's id, stored bare."""
    bare = _doc_id(PDF_COLLECTION, f"memo.pdf:p{id_page}", 0)
    meta = {
        "source_key": "memo.pdf",
        "category": "episodic",
        "page": id_page,
        "chunk": 0,
        "user_id": user_id,
        "tier": tier,
        **extra,
    }
    await col.upsert(
        ids=[bare],
        documents=["legacy"],
        metadatas=[meta],
        embeddings=[[0.1, 0.2, 0.3]],
    )
    return bare


async def test_a_private_reindex_removes_the_callers_own_legacy_tail_only() -> None:
    col = await _collection()
    own_tail = await _legacy_row(col, 2, user_id="alice", tier="private")
    foreign = await _legacy_row(col, 3, user_id="bob", tier="private")
    corpus = await _legacy_row(col, 4, user_id="alice", tier="corpus")
    rewritten = await _legacy_row(col, 1, user_id="alice", tier="private")
    await _index_pdf(
        col, "episodic/memo.pdf", _pdf("gamma"), user_id="alice", tier="private"
    )
    after = await _rows(col)
    assert own_tail not in after
    assert {foreign, corpus} <= set(after)
    # the same LOGICAL chunk is in the new set: not a tail (as the md writer).
    assert rewritten in after


@pytest.mark.parametrize(
    "extra",
    [{"category": "procedural"}, {"chunk": 7}, {"page": 9}],
    ids=["other-category", "not-this-chunk-id", "not-this-page-id"],
)
async def test_only_ids_this_document_writes_are_removed(
    extra: dict[str, Any],
) -> None:
    """A row that merely CLAIMS this source_key is not this document's chunk."""
    col = await _collection()
    kept = await _legacy_row(col, 2, user_id=CURATOR, tier="corpus", **extra)
    await _index_pdf(col, "episodic/memo.pdf", _pdf("gamma"))
    assert kept in await _rows(col)


async def test_an_unauthorized_tail_is_refused_before_anything_is_written() -> None:
    col = await _collection()
    await _index_pdf(col, "episodic/memo.pdf", _pdf("alpha", "beta"))
    before = await _rows(col)
    tail = _doc_id(PDF_COLLECTION, "memo.pdf:p2", 0)

    async def refuse(_m: Any, _u: Any, _layer: str, key: str, **_: Any) -> None:
        if key.endswith(tail):
            raise ManifestAuthorizationError("refused")

    manifest = AsyncMock()
    with (
        patch("audittrace.routes.memory_fold_tail.authorize_write", refuse),
        patch("audittrace.routes.memory_pdf.pipeline.authorize_write", AsyncMock()),
        pytest.raises(ManifestAuthorizationError),
    ):
        await _index_pdf(col, "episodic/memo.pdf", _pdf("gamma"), manifest=manifest)
    assert await _rows(col) == before


async def test_a_tail_audit_failure_is_not_reported_as_a_bad_pdf(
    _audit: AsyncMock,
) -> None:
    col = await _collection()
    await _index_pdf(col, "episodic/memo.pdf", _pdf("alpha", "beta"))
    _audit.side_effect = RuntimeError("audit down")
    with pytest.raises(HTTPException) as raised:
        await _index_pdf(col, "episodic/memo.pdf", _pdf("gamma"))
    assert raised.value.status_code == 500


async def test_republishing_a_shorter_pdf_stops_recalling_the_old_pages(
    client: TestClient,
) -> None:
    """End to end through the route: another user recalls only the new text."""
    chroma = await MockChromaDBFactory().get_client()
    key = f"{CURATOR}/episodic/lantern.pdf"
    other = _user("someone-else")
    for data, expected in (
        (_pdf("Lantern Room one", "Lantern Room two", "Lantern Room three"), 3),
        (_pdf("Lantern Room revised"), 1),
    ):
        with _curator(chroma, key, data, CURATOR_SCOPE):
            response = client.post(
                "/memory/index",
                params={
                    "file": key,
                    "collections": PDF_COLLECTION,
                    "promote": "corpus",
                },
                headers={"Authorization": "Bearer fake-token"},
            )
        assert response.status_code == 200, response.text
        docs = await _service(chroma).search(other, "Lantern Room", k=20)
        assert len(docs) == expected
    assert [d.page_content for d in docs] == ["Lantern Room revised"]
