"""IR-1 IMAGE-INGEST -- the contract on the server side, against today's product.

Every test here runs today's code and fails on an ASSERTION about behaviour (a missing
route, scope, column, field or refusal text), never on an import. Controls are named
``test_control_...`` and are green today by design.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from audittrace import auth
from audittrace.config import Settings
from audittrace.db import models
from audittrace.routes import memory_scan
from audittrace.services.scan_request_publisher import ScanRequestEnvelope
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import (
    CORPUS_IMAGE_SCOPE,
    HEIC,
    PATH,
    PSD,
    SVG,
    UPLOAD_SCOPE,
    USER,
    ZIP,
    png,
)

REPO = Path(__file__).resolve().parent.parent
REALMS = ("keycloak/realm-audittrace.json", "charts/audittrace/files/realm-audittrace.json")
RESTRICTED = "audittrace-restricted"


def _post(client: Any, files: list[tuple[str, bytes, str]], scope: str, **params: str) -> Any:
    parts = [("files", (name, data, ctype)) for name, data, ctype in files]
    with identity(USER, scope):
        return client.post(PATH, files=parts, params=params, headers=bearer(USER))


class TestIntakeRoute:
    def test_control_the_pdf_upload_route_exists(self, app: Any) -> None:
        assert "/memory/upload" in app.openapi()["paths"]

    def test_the_image_routes_are_registered(self, app: Any) -> None:
        assert {"/memory/images", "/memory/images/{image_id}"} <= set(app.openapi()["paths"])

    def test_one_png_is_accepted_for_scanning(self, client: Any) -> None:
        answer = _post(client, [("a.png", png(), "image/png")], UPLOAD_SCOPE)
        assert answer.status_code == 202, answer.text
        item = answer.json()["items"][0]
        assert item["status"] == "pending_scan"
        assert item["tier"] == "private"
        assert len(item["sha256_original"]) == 64

    def test_bulk_answers_one_item_per_file_in_order(self, client: Any) -> None:
        files = [(f"{i}.png", png(4 + i, 4), "image/png") for i in range(3)]
        answer = _post(client, files, UPLOAD_SCOPE)
        assert answer.status_code == 202, answer.text
        assert [i["index"] for i in answer.json()["items"]] == [0, 1, 2]

    @pytest.mark.parametrize(
        ("name", "data", "ctype", "code"),
        [
            ("a.svg", SVG, "image/svg+xml", "image_svg_not_supported"),
            ("a.psd", PSD, "image/vnd.adobe.photoshop", "image_format_not_supported"),
            ("a.zip", ZIP, "application/zip", "image_archive_not_supported"),
            ("a.heic", HEIC, "image/heic", "image_heic_not_enabled"),
            ("a.jpg", png(), "image/jpeg", "image_type_mismatch"),
            ("a.png", b"", "image/png", "image_empty"),
        ],
    )
    def test_a_refused_file_says_why(
        self, client: Any, name: str, data: bytes, ctype: str, code: str
    ) -> None:
        answer = _post(client, [(name, data, ctype)], UPLOAD_SCOPE)
        # every file refused: 422 with the same per-item body (never a bare 400)
        assert answer.status_code == 422, answer.text
        item = answer.json()["items"][0]
        assert item["status"] == "refused"
        assert item["code"] == code
        assert "not supported" in item["message"] or "does not match" in item["message"] or "empty" in item["message"]

    def test_without_the_upload_scope_it_is_403_naming_the_scope(self, client: Any) -> None:
        answer = _post(client, [("a.png", png(), "image/png")], "memory:episodic:write")
        assert answer.status_code == 403
        assert UPLOAD_SCOPE in answer.text

    def test_corpus_tier_needs_the_corpus_image_scope(self, client: Any) -> None:
        answer = _post(client, [("a.png", png(), "image/png")], UPLOAD_SCOPE, tier="corpus")
        assert answer.status_code == 403
        assert CORPUS_IMAGE_SCOPE in answer.text

    def test_an_unknown_tier_is_400_with_the_allowed_values(self, client: Any) -> None:
        answer = _post(client, [("a.png", png(), "image/png")], UPLOAD_SCOPE, tier="public")
        assert answer.status_code == 400
        assert "private" in answer.text and "corpus" in answer.text

    def _upload(self, client: Any, monkeypatch: pytest.MonkeyPatch, name: str, data: bytes, ctype: str) -> Any:
        from audittrace import config

        monkeypatch.setenv("AUDITTRACE_MINIO_SECRET_KEY", "not-a-real-key-for-a-unit-test")
        monkeypatch.setenv("AUDITTRACE_MINIO_ACCESS_KEY", "unit")
        config.get_settings.cache_clear()
        with identity(USER, "memory:episodic:write"):
            return client.post("/memory/upload", params={"layer": "episodic"}, files={"file": (name, data, ctype)}, headers=bearer(USER))

    def test_the_pdf_upload_route_points_an_image_to_the_image_route(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        answer = self._upload(client, monkeypatch, "a.png", png(), "image/png")
        assert answer.status_code == 400
        assert PATH in answer.json()["detail"]


class TestClosedVocabularies:
    def test_control_the_event_class_set_is_closed_today(self) -> None:
        assert "image_gen" in memory_scan._EVENT_CLASS_VALUES

    def test_the_image_ingest_event_class_is_in_the_closed_set(self) -> None:
        assert "image_ingest" in memory_scan._EVENT_CLASS_VALUES

    def test_the_corpus_image_scope_is_in_the_catalogue(self) -> None:
        assert CORPUS_IMAGE_SCOPE in auth.ALL_SCOPES

    def test_control_the_upload_scope_is_in_the_catalogue(self) -> None:
        assert UPLOAD_SCOPE in auth.ALL_SCOPES

    def test_control_the_corpus_image_scope_is_privileged(self) -> None:
        from audittrace.identity import is_privileged_scope

        assert is_privileged_scope([CORPUS_IMAGE_SCOPE]) is True

    @pytest.mark.parametrize(
        "field",
        [
            "image_ingest_max_bytes",
            "image_ingest_max_pixels",
            "image_ingest_max_files",
            "image_ingest_intake_concurrency",
        ],
    )
    def test_the_switches_are_settings(self, field: str) -> None:
        assert field in Settings.model_fields


class TestManifest:
    def test_control_memory_items_is_the_pdf_manifest(self) -> None:
        assert models.MemoryItem.__tablename__ == "memory_items"

    def test_the_image_manifest_is_its_own_table(self) -> None:
        assert hasattr(models, "ImageItem")
        assert models.ImageItem.__tablename__ == "image_items"

    @pytest.mark.parametrize(
        "column",
        [
            "id", "owner_user_id", "tier", "state", "refusal_code", "source_uri",
            "sha256_original", "sha256_clean", "sha256_thumbnail", "phash",
            "detected_format", "clean_format", "width", "height", "bytes_original",
            "bytes_clean", "warnings", "trace_id", "created_at_ms", "modified_at_ms",
            "deleted_at_ms", "indexed_at_ms", "index_attempts", "index_failed_at_ms",
            "index_failure_code", "rights_expires_at_ms",
            "source_name", "sources_sha256",
        ],
    )
    def test_the_image_manifest_has_the_column(self, column: str) -> None:
        table = getattr(models, "ImageItem", None)
        assert table is not None and column in table.__table__.columns

    def test_memory_items_gains_no_image_column(self) -> None:
        names = set(models.MemoryItem.__table__.columns.keys())
        assert not {n for n in names if "phash" in n or n.startswith("image_")}
        assert hasattr(models, "ImageItem")


class TestScanEnvelope:
    def _envelope(self, **extra: Any) -> ScanRequestEnvelope:
        return ScanRequestEnvelope(
            scan_id="s", user_id=USER, trace_id="t", object_uri="s3://b/k",
            object_sha256="0" * 64, size_bytes=1, claimed_content_type="image/png",
            traceparent="", **extra,
        )

    def test_control_the_envelope_is_flat(self) -> None:
        assert self._envelope().as_amqp_payload()["object_uri"] == "s3://b/k"

    def test_the_default_pipeline_is_document(self) -> None:
        assert self._envelope().as_amqp_payload()["pipeline"] == "document"

    def test_an_image_envelope_says_so(self) -> None:
        assert self._envelope(pipeline="image").as_amqp_payload()["pipeline"] == "image"


def _client_block(text: str, client_id: str) -> str:
    """The text of one client entry (the chart copy is a Helm template, not plain JSON)."""
    marker = f'"clientId": "{client_id}"'
    assert text.count(marker) == 1, f"{client_id}: {text.count(marker)} entries"
    start = text.index(marker)
    following = text.find('"clientId":', start + len(marker))
    return text[start : following if following != -1 else len(text)]


class TestRealm:
    @pytest.mark.parametrize("path", REALMS)
    def test_control_the_restricted_client_exists(self, path: str) -> None:
        assert _client_block((REPO / path).read_text(), RESTRICTED)

    @pytest.mark.parametrize("path", REALMS)
    def test_control_the_upload_scope_is_declared(self, path: str) -> None:
        assert f'"name": "{UPLOAD_SCOPE}"' in (REPO / path).read_text()

    @pytest.mark.parametrize("path", REALMS)
    def test_the_corpus_image_scope_is_declared(self, path: str) -> None:
        assert f'"name": "{CORPUS_IMAGE_SCOPE}"' in (REPO / path).read_text()

    @pytest.mark.parametrize("path", REALMS)
    def test_the_restricted_client_never_holds_the_corpus_image_scope(self, path: str) -> None:
        text = (REPO / path).read_text()
        assert f'"name": "{CORPUS_IMAGE_SCOPE}"' in text, "the scope is not declared yet"
        assert CORPUS_IMAGE_SCOPE not in _client_block(text, RESTRICTED)

    @pytest.mark.parametrize("path", REALMS)
    def test_one_client_can_actually_upload(self, path: str) -> None:
        """Declared but bound to no client today: a scope nobody holds is a closed door."""
        text = (REPO / path).read_text()
        holders = [m for m in re.finditer(r'"clientId": "([^"]+)"', text) if UPLOAD_SCOPE in _client_block(text, m.group(1))]
        assert holders
