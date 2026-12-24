"""#508 round 9: a changed file never keeps an earlier chunk of a skipped page.

A new version of a PDF at the same key redacts page 2 and page 2 then yields no
text (flattened, OCR empty or off, unknown policy, timeout). Under the round 8
rule the earlier, UNREDACTED chunk stayed stored and recallable by other users.
Now an earlier chunk of a skipped page stays only when its ``document_hash`` is
the new file's (the same bytes).

OCR is stubbed (no Tesseract binary in the test host); the empty result is the
value Tesseract returns for a blank or logo-only page.

Falsifiable: drop the hash comparison (keep on any non-removing skip) and every
redaction case fails; treat a missing hash as equal and the legacy test fails.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pymupdf
import pytest

from audittrace.db.factory import MockChromaDBFactory
from audittrace.routes.memory_pdf import pipeline
from audittrace.services.semantic import ChromaSemanticService
from tests.test_corpus_publish_recall_e2e import (  # noqa: F401
    CURATOR,
    _fresh_registry_with_handlers,
    _mock_nomic_embed,
    _service,
    _user,
)
from tests.test_index_reindex_leftovers import (
    PDF_COLLECTION,
    _collection,
    _index_pdf,
    _pdf,
    _rows,
)
from tests.test_index_tail_removal_rules import TAIL_EMIT, _Clock, _ocr, _settings

KEY = "episodic/memo.pdf"
SECRET = "SECRET iban CH93 0076 2011 6238"
OTHER_USER = "11111111-2222-3333-4444-555555555555"
V1 = ("page one", SECRET, "page three")


@pytest.fixture(autouse=True)
def _audit() -> Iterator[AsyncMock]:
    with patch(TAIL_EMIT, new=AsyncMock()) as emit:
        yield emit


def _new_version(*, applied: bool, image: bool) -> bytes:
    """Version 2: page 2 redacted over its whole area.

    *applied* removes the text (a correct redaction); otherwise the mark stays
    unapplied. *image* puts a raster on the page (a logo, or the flattening)."""
    with pymupdf.open(stream=_pdf(*V1), filetype="pdf") as doc:
        page = doc[1]
        page.add_redact_annot(page.rect)
        if applied:
            page.apply_redactions()
        if image:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
            pix.clear_with(200)
            page.insert_image(pymupdf.Rect(10, 10, 60, 60), pixmap=pix)
        return doc.tobytes()


def _flattened() -> bytes:
    """A correctly redacted page 2, flattened to an image of the blank page."""
    with (
        pymupdf.open(stream=_new_version(applied=True, image=False)) as doc,
        pymupdf.open() as out,
    ):
        for i in range(len(V1)):
            if i == 1:
                pix = doc[i].get_pixmap(dpi=72)
                page = out.new_page()
                page.insert_image(page.rect, pixmap=pix)
            else:
                out.insert_pdf(doc, from_page=i, to_page=i)
        return out.tobytes()


@contextmanager
def _run(case: str) -> Iterator[None]:
    """The re-index settings of one row of the r8 F1 table."""
    empty_ocr = _ocr("", "no_text_layer", 0.0)
    if case in ("flattened-ocr-on", "logo-ocr-on"):
        with empty_ocr:
            yield
    elif case == "flattened-ocr-off":
        with _settings(pdf_ocr_enabled=False):
            yield
    elif case == "clip-extract-unapplied-ocr-off":
        with _settings(pdf_redaction_policy="clip-extract", pdf_ocr_enabled=False):
            yield
    elif case == "unknown-policy":
        with _settings(pdf_redaction_policy="typo"):
            yield
    elif case == "timeout":
        with patch.object(pipeline, "time", _Clock(2)):
            yield
    else:
        assert case == "image-probe-error"
        with patch.object(pymupdf.Page, "get_images", side_effect=RuntimeError("x")):
            yield


def _source(case: str) -> bytes:
    if case.startswith("flattened") or case == "image-probe-error":
        return _flattened()
    if case == "logo-ocr-on":
        return _new_version(applied=True, image=True)
    return _new_version(applied=False, image=True)


async def _stored(col: Any) -> str:
    return " ".join(document for document, _ in (await _rows(col)).values())


async def _recalled(chroma: Any) -> str:
    """What a second, non-admin user gets from recall."""
    docs = await _service(chroma).search(_user(OTHER_USER), "iban", k=20)
    return " ".join(d.page_content for d in docs)


async def _client_and_collection() -> tuple[Any, Any]:
    chroma = await MockChromaDBFactory().get_client()
    name = ChromaSemanticService._physical_corpus(PDF_COLLECTION)
    return chroma, await chroma.get_or_create_collection(name=name)


@pytest.mark.parametrize(
    "case",
    [
        "flattened-ocr-on",
        "flattened-ocr-off",
        "logo-ocr-on",
        "clip-extract-unapplied-ocr-off",
        "unknown-policy",
        "timeout",
        "image-probe-error",
    ],
)
async def test_a_redacted_new_version_leaves_no_secret_behind(case: str) -> None:
    chroma, col = await _client_and_collection()
    await _index_pdf(col, KEY, _pdf(*V1))
    assert SECRET in await _stored(col)
    assert SECRET in await _recalled(chroma)  # non-vacuous: recall reaches it.

    with _run(case):
        await _index_pdf(col, KEY, _source(case))

    assert "SECRET" not in await _recalled(chroma)
    assert "SECRET" not in await _stored(col)


async def test_the_same_bytes_and_a_transient_skip_keep_the_chunk() -> None:
    col = await _collection()
    data = _pdf(*V1)
    await _index_pdf(col, KEY, data)
    before = await _rows(col)

    with patch.object(pipeline, "time", _Clock(2)):
        await _index_pdf(col, KEY, data)

    assert await _rows(col) == before


async def test_a_chunk_without_a_document_hash_counts_as_changed() -> None:
    col = await _collection()
    data = _pdf(*V1)
    await _index_pdf(col, KEY, data)
    rows = await _rows(col)
    await col.delete(ids=list(rows))
    await col.add(
        ids=list(rows),
        documents=[document for document, _ in rows.values()],
        metadatas=[
            {k: v for k, v in meta.items() if k != "document_hash"}
            for _, meta in rows.values()
        ],
    )

    with patch.object(pipeline, "time", _Clock(2)):
        await _index_pdf(col, KEY, data)

    # page 1 was re-written (with its hash); pages 2 and 3 had none.
    assert [m["page"] for _, m in (await _rows(col)).values()] == [1]
