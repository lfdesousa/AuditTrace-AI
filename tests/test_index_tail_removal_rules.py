"""#508 round 8: which earlier chunks a PDF re-index removes, and in what order.

* A page the run skipped loses its earlier chunks only when the cause is
  deterministic (:data:`REMOVING_SKIP_CAUSES`); every other cause keeps them.
* The removal is audited BEFORE anything is deleted (write-ahead), in the PDF
  tail and in the markdown writer's stale tail: no audit row, no delete.

Falsifiable: widen the removing set, stop recording one skip, move the audit
after the delete, or delete when the audit raises, and the named tests fail.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pymupdf
import pytest
from fastapi import HTTPException

from audittrace.config import get_settings
from audittrace.db.factory import MockChromaDBFactory
from audittrace.routes.memory import _index_md_objects
from audittrace.routes.memory_pdf import pipeline
from tests.test_corpus_publish_recall_e2e import (  # noqa: F401
    CURATOR,
    _fresh_registry_with_handlers,
    _mock_nomic_embed,
    _user,
)
from tests.test_index_reindex_leftovers import (
    _collection,
    _index_pdf,
    _minio,
    _pdf,
    _rows,
    _words,
)

KEY = "episodic/memo.pdf"
TEXTS = ("page one", "page two", "page three", "page four")
#: only "page three" (11 bytes of page text, newline included) is over this cap.
PAGE_CAP = 10
TAIL_EMIT = "audittrace.routes.memory_fold_tail.emit_memory_audit_event"


def _with_redaction(page_no: int) -> bytes:
    with pymupdf.open(stream=_pdf(*TEXTS), filetype="pdf") as doc:
        doc[page_no - 1].add_redact_annot(pymupdf.Rect(500, 780, 550, 790))
        return doc.tobytes()


def _with_raster(page_no: int, pages: tuple[str, ...] = TEXTS) -> bytes:
    """*pages* with page *page_no* turned into an image of itself."""
    with (
        pymupdf.open(stream=_pdf(*pages), filetype="pdf") as doc,
        pymupdf.open() as out,
    ):
        for i in range(len(pages)):
            if i + 1 == page_no:
                pix = doc[i].get_pixmap(dpi=100)
                page = out.new_page()
                page.insert_image(page.rect, pixmap=pix)
            else:
                out.insert_pdf(doc, from_page=i, to_page=i)
        return out.tobytes()


class _Clock:
    """``time`` for the pipeline: over the parse budget from page *k* on."""

    def __init__(self, k: int) -> None:
        self.calls = -1
        self.k = k

    def monotonic(self) -> float:
        self.calls += 1
        return 0.0 if self.calls < self.k else 1e9


@contextmanager
def _settings(**over: Any) -> Iterator[None]:
    settings = get_settings().model_copy(update=over)
    with patch.object(pipeline, "get_settings", lambda: settings):
        yield


def _ocr(text: str, source: str, confidence: float) -> Any:
    return patch.object(
        pipeline, "_ocr_render_page", lambda page, **_: (text, source, confidence)
    )


def _ocr_works() -> Any:
    return _ocr("page two", "ocr", 0.9)


async def _pages(col: Any) -> list[int]:
    return sorted(m["page"] for _, m in (await _rows(col)).values())


@pytest.fixture
def audit() -> Iterator[AsyncMock]:
    with patch(TAIL_EMIT, new=AsyncMock()) as emit:
        yield emit


@contextmanager
def _cause(name: str) -> Iterator[None]:
    """Make the re-index skip pages for exactly one cause."""
    if name == "parse_timeout":
        with patch.object(pipeline, "time", _Clock(3)):
            yield
    elif name == "redaction_rejected":
        with _settings(pdf_redaction_policy="reject"):
            yield
    elif name == "unknown_redaction_policy":
        with _settings(pdf_redaction_policy="typo"):
            yield
    elif name == "max_page_text":
        with _settings(pdf_max_page_text_bytes=PAGE_CAP):
            yield
    elif name == "ocr_disabled":
        with _settings(pdf_ocr_enabled=False):
            yield
    elif name == "ocr_no_text":
        with _ocr("", "no_text_layer", 0.0):
            yield
    else:
        assert name == "image_probe_error"
        with patch.object(pymupdf.Page, "get_images", side_effect=RuntimeError("x")):
            yield


def _source(name: str) -> bytes:
    if name.startswith("ocr") or name == "image_probe_error":
        return _with_raster(2)
    if "redaction" in name:
        return _with_redaction(2)
    return _pdf(*TEXTS)


async def _index_clean(col: Any, data: bytes) -> None:
    """A run with nothing skipped."""
    with _ocr_works(), _settings(pdf_redaction_policy="clip-extract"):
        await _index_pdf(col, KEY, data)


@pytest.mark.parametrize(
    ("cause", "left"),
    [
        # the two deterministic causes: the skipped pages' chunks go.
        ("redaction_rejected", [1]),
        ("max_page_text", [1, 2, 4]),
        # every other cause: they stay.
        ("parse_timeout", [1, 2, 3, 4]),
        ("unknown_redaction_policy", [1, 2, 3, 4]),
        ("ocr_disabled", [1, 2, 3, 4]),
        ("ocr_no_text", [1, 2, 3, 4]),
        ("image_probe_error", [1, 2, 3, 4]),
    ],
)
async def test_a_skipped_page_loses_its_chunks_only_for_a_deterministic_cause(
    cause: str, left: list[int], audit: AsyncMock
) -> None:
    col = await _collection()
    data = _source(cause)
    await _index_clean(col, data)
    before = await _rows(col)
    assert await _pages(col) == [1, 2, 3, 4]

    with _cause(cause):
        await _index_pdf(col, KEY, data)

    assert await _pages(col) == left
    if len(left) == 4:
        audit.assert_not_awaited()
    else:
        audit.assert_awaited_once()
        assert audit.await_args.kwargs["detail_extra"]["removed"] == 4 - len(left)
    # a later clean re-index converges on the first one again.
    await _index_clean(col, data)
    assert await _rows(col) == before


@pytest.mark.parametrize(
    ("cause", "data", "left"),
    [
        # the run stopped at page 2: pages 2.. are all kept, also the ones the
        # new, shorter document no longer has.
        ("parse_timeout", _pdf("new one", "new two"), [1, 2, 3, 4]),
        # the run went to the end: only the skipped page is kept, the pages
        # past the new length go.
        ("ocr_no_text", _with_raster(2, TEXTS[:2]), [1, 2]),
    ],
    ids=["stopped-early", "ran-to-the-end"],
)
async def test_a_shorter_document_with_a_kept_skip(
    cause: str, data: bytes, left: list[int], audit: AsyncMock
) -> None:
    col = await _collection()
    await _index_clean(col, _with_raster(2))
    with (
        patch.object(pipeline, "time", _Clock(2))
        if cause == "parse_timeout"
        else (_cause(cause))
    ):
        await _index_pdf(col, KEY, data)
    assert await _pages(col) == left
    await _index_clean(col, data)
    assert await _pages(col) == [1, 2]


async def test_a_kept_skip_before_a_redaction_reject_stays_kept(
    audit: AsyncMock,
) -> None:
    col = await _collection()
    with pymupdf.open(stream=_with_raster(2), filetype="pdf") as doc:
        doc[2].add_redact_annot(pymupdf.Rect(500, 780, 550, 790))
        data = doc.tobytes()
    await _index_clean(col, data)
    with _ocr("", "no_text_layer", 0.0), _settings(pdf_redaction_policy="reject"):
        await _index_pdf(col, KEY, data)
    assert await _pages(col) == [1, 2]


# -- write-ahead audit --------------------------------------------------------


class _Manifest:
    """Records the tombstones; authorizes everything."""

    def __init__(self, order: list[str]) -> None:
        self.order = order

    async def record_delete(self, *_: Any, **__: Any) -> None:
        self.order.append("tombstone")


async def _refold(col: Any, writer: str, manifest: Any) -> None:
    """Fold a document that is shorter than the stored one (see ``_seed``)."""
    if writer == "pdf":
        with (
            patch("audittrace.routes.memory_pdf.pipeline.authorize_write", AsyncMock()),
            patch("audittrace.routes.memory_fold_tail.authorize_write", AsyncMock()),
            patch(
                "audittrace.routes.memory_pdf.pipeline._flush_pdf_manifest", AsyncMock()
            ),
        ):
            await _index_pdf(col, KEY, _pdf("gamma"), manifest=manifest)
        return
    text = b"# Short\n\ngamma\n" if writer == "md" else b""
    with (
        patch("audittrace.routes.memory.authorize_write", AsyncMock()),
        patch("audittrace.routes.memory_fold_tail.authorize_write", AsyncMock()),
        patch("audittrace.routes.memory._flush_md_manifest", AsyncMock()),
    ):
        await _index_md(col, text, manifest)


async def _index_md(col: Any, data: bytes, manifest: Any = None) -> None:
    await _index_md_objects(
        col,
        _minio(data),
        "memory-shared",
        [{"key": "episodic/memo.md", "filename": "memo.md"}],
        "decisions",
        category="episodic",
        user_id=CURATOR,
        tier="corpus",
        user=_user(CURATOR),
        manifest_service=manifest,
        caller_can_write_shared=True,
    )


async def _seed(writer: str) -> tuple[Any, list[str]]:
    """A long first fold; returns the collection and the ids a shorter fold
    must remove."""
    if writer == "pdf":
        col = await _collection()
        await _index_pdf(col, KEY, _pdf("alpha", "beta", "delta"))
    else:
        chroma = await MockChromaDBFactory().get_client()
        col = await chroma.get_or_create_collection(name="decisions_v2")
        await _index_md(col, f"# Long\n\n{_words('word', 1500)}\n".encode())
    ids = list(await _rows(col))
    assert len(ids) >= 3  # non-vacuous: there is a tail.
    return col, ids if writer == "md-blank" else ids[1:]


WRITERS = ["pdf", "md", "md-blank"]


@pytest.mark.parametrize("writer", WRITERS)
async def test_the_audit_row_is_written_before_anything_is_removed(
    writer: str,
) -> None:
    col, tail = await _seed(writer)
    order: list[str] = []
    real_delete = col.delete

    async def emit(**_: Any) -> None:
        order.append("audit")

    async def delete(**kwargs: Any) -> Any:
        order.append("delete")
        return await real_delete(**kwargs)

    with patch(TAIL_EMIT, emit), patch.object(col, "delete", delete):
        await _refold(col, writer, _Manifest(order))

    assert order[0] == "audit" and order[-1] == "delete"
    assert order == ["audit", *["tombstone"] * len(tail), "delete"]
    assert not set(tail) & set(await _rows(col))


@pytest.mark.parametrize("writer", WRITERS)
async def test_without_an_audit_row_nothing_is_removed_and_the_run_fails(
    writer: str,
) -> None:
    col, tail = await _seed(writer)
    order: list[str] = []
    with (
        patch(TAIL_EMIT, AsyncMock(side_effect=RuntimeError("audit down"))),
        pytest.raises(HTTPException) as raised,
    ):
        await _refold(col, writer, _Manifest(order))
    assert raised.value.status_code == 500
    assert "nothing was removed" in raised.value.detail
    assert order == []
    assert set(tail) <= set(await _rows(col))


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_failed_delete_leaves_the_audit_row_and_a_retry_repeats_both(
    writer: str, audit: AsyncMock
) -> None:
    col, tail = await _seed(writer)
    with (
        patch.object(col, "delete", AsyncMock(side_effect=RuntimeError("chroma"))),
        pytest.raises(RuntimeError, match="chroma"),
    ):
        await _refold(col, writer, _Manifest([]))
    assert audit.await_count == 1
    assert set(tail) <= set(await _rows(col))

    await _refold(col, writer, _Manifest([]))
    assert audit.await_count == 2
    assert not set(tail) & set(await _rows(col))
