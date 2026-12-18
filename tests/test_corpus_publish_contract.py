"""Contract of the curator's corpus write path (WEBUI-CURATOR-TOOL items 5(a)-(c)).

Destination: ``tests/test_corpus_publish_contract.py``. A curator publishes one of
their OWN private-tier objects (already uploaded; a PDF already scanned clean) to
the shared corpus with ``POST /memory/index?file=<own key>&promote=corpus``.
The request is refused unless the token carries ``memory:corpus:<collection>:write``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

SUB = "curator-sub"
OWN_KEY = f"{SUB}/episodic/programme-note.md"
BEARER = {"Authorization": "Bearer fake-token"}


@pytest.fixture(autouse=True)
def _mock_nomic_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "audittrace.routes.memory.embed_via_nomic",
        AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]),
    )


@contextmanager
def _caller(scope: str) -> Iterator[AsyncMock]:
    """A JWT caller ``SUB`` with *scope*, object storage and ChromaDB mocked. Yields the collection mock."""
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
    with (
        patch("audittrace.auth.get_settings") as settings,
        patch("audittrace.auth._get_jwks_keys", return_value=["fake-key"]),
        patch(
            "audittrace.auth._decode_jwt_with_allowed_issuers",
            return_value={"sub": SUB, "scope": scope},
        ),
        patch("audittrace.routes.memory._get_minio_client", return_value=minio),
        patch("audittrace.routes.memory.get_chromadb", return_value=chroma),
    ):
        settings.return_value = MagicMock(auth_enabled=True, auth_required=True)
        yield collection


class TestPublishToCorpus:
    def test_publish_without_corpus_scope_is_403(self, client: TestClient) -> None:
        """Layer write alone never reaches the corpus. Neuter: drop the scope check on ``promote=corpus`` -> 200."""
        with _caller("memory:episodic:write") as collection:
            response = client.post(
                "/memory/index",
                params={
                    "file": OWN_KEY,
                    "collections": "decisions",
                    "promote": "corpus",
                },
                headers=BEARER,
            )
        assert response.status_code == 403, response.text
        assert "memory:corpus:decisions:write" in response.json()["detail"]
        collection.upsert.assert_not_called()

    def test_publish_with_corpus_scope_writes_corpus_tier(
        self, client: TestClient
    ) -> None:
        """Neuter: ignore ``promote`` (today's behaviour) -> the chunks are written private."""
        with _caller(
            "memory:episodic:write memory:corpus:decisions:write"
        ) as collection:
            response = client.post(
                "/memory/index",
                params={
                    "file": OWN_KEY,
                    "collections": "decisions",
                    "promote": "corpus",
                },
                headers=BEARER,
            )
        assert response.status_code == 200, response.text
        assert response.json()["tier"] == "corpus"
        metadatas = collection.upsert.call_args.kwargs["metadatas"]
        assert metadatas and {m["tier"] for m in metadatas} == {"corpus"}

    def test_scope_for_another_collection_is_not_enough(
        self, client: TestClient
    ) -> None:
        with _caller("memory:episodic:write memory:corpus:skills:write") as collection:
            response = client.post(
                "/memory/index",
                params={
                    "file": OWN_KEY,
                    "collections": "decisions",
                    "promote": "corpus",
                },
                headers=BEARER,
            )
        assert response.status_code == 403, response.text
        collection.upsert.assert_not_called()

    def test_unknown_promote_value_is_400(self, client: TestClient) -> None:
        with _caller("memory:episodic:write memory:corpus:decisions:write"):
            response = client.post(
                "/memory/index",
                params={
                    "file": OWN_KEY,
                    "collections": "decisions",
                    "promote": "everyone",
                },
                headers=BEARER,
            )
        assert response.status_code == 400, response.text

    def test_plain_index_reports_its_tier(self, client: TestClient) -> None:
        """The UI shows where the document landed: the response names the tier (additive field)."""
        with _caller("memory:episodic:write") as collection:
            response = client.post(
                "/memory/index",
                params={"file": OWN_KEY, "collections": "decisions"},
                headers=BEARER,
            )
        assert response.status_code == 200, response.text
        assert response.json()["tier"] == "private"
        assert {m["tier"] for m in collection.upsert.call_args.kwargs["metadatas"]} == {
            "private"
        }


class TestUploadNeverSilentlyChangesTier:
    @pytest.fixture(autouse=True)
    def _no_real_object_storage(self) -> Iterator[None]:
        with patch(
            "audittrace.routes.memory._get_minio_client", return_value=MagicMock()
        ):
            yield

    def test_pdf_upload_with_promote_corpus_is_400(self, client: TestClient) -> None:
        """A PDF goes to quarantine and then to the uploader's private tier; asking for corpus at upload is
        refused like it is for markdown (never silently downgraded). Neuter: resolve the tier after the PDF branch."""
        response = client.post(
            "/memory/upload",
            params={"layer": "episodic", "promote": "corpus"},
            files={
                "file": (
                    "programme.pdf",
                    BytesIO(b"%PDF-1.4 fake-content"),
                    "application/pdf",
                )
            },
        )
        assert response.status_code == 400, response.text

    def test_markdown_upload_with_promote_corpus_is_400(
        self, client: TestClient
    ) -> None:
        """Control (green today): the markdown path already refuses."""
        response = client.post(
            "/memory/upload",
            params={"layer": "episodic", "promote": "corpus"},
            files={"file": ("note.md", BytesIO(b"# note"), "text/markdown")},
        )
        assert response.status_code == 400, response.text


class TestPapersCorpusScope:
    """Only if the operator answers Q1 yes: PDFs publish into ``ai_research_papers``."""

    def test_papers_corpus_scopes_are_declared(self) -> None:
        from audittrace.auth import ALL_SCOPES

        assert "memory:corpus:ai_research_papers:write" in ALL_SCOPES
        assert "memory:corpus:ai_research_papers:read" in ALL_SCOPES
