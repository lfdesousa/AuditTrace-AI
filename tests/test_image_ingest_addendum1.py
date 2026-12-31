"""IR-1 ADDENDUM-1 -- the memory-server side of gate r1 (B2, B5, S4 to S6, S8 to S12).

Controls (``test_control_...``) are green today by design. Every other test is red today, on an
assertion about today's product or because a module of the work unit does not exist yet (those
import INSIDE the test, so each id is collected and counted). No test waits on a clock.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from audittrace.config import Settings
from audittrace.db import models
from audittrace.memory_body_limit_middleware import MemoryBodyLimitMiddleware
from audittrace.routes.memory_upload.quarantine import quarantine_key
from audittrace.services.memory_write_limit import request_body_ceiling
from tests._evidence_rig import bearer, identity
from tests._image_ingest_ast_rules_a1 import violations_a1
from tests._image_ingest_closure import closure, decoder_sites
from tests._image_ingest_rig import NAME_MARKER, OTHER, PATH, UPLOAD_SCOPE, USER, png
from tests._image_ingest_rig_a1 import FORMATS, LABEL_KEYS, OUTCOMES, STAGES, TIERS, leak_rig_a1

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "audittrace"
INGEST = "audittrace.services.image_ingest"
PACKAGES = (SRC / "services" / "image_ingest", SRC / "routes" / "memory_images", SRC / "services" / "image_store")
TODAY_CEILING = 26214400
PDF_DECODER_SITES = {("audittrace/routes/memory_pdf/extraction.py", "PIL"), ("audittrace/routes/memory_pdf/extraction.py", "pytesseract"),
                     ("audittrace/routes/memory_pdf/pipeline.py", "pymupdf")}
IMAGE_ITEMS = [
    "id", "owner_user_id", "tier", "state", "refusal_code", "source_uri", "source_name", "sources_outcome", "sources_sha256",
    "sources_etag", "sources_served_from_cache", "policy_sha256", "sha256_original", "sha256_clean", "sha256_thumbnail", "phash", "detected_format",
    "clean_format", "width", "height", "bytes_original", "bytes_clean", "warnings", "trace_id", "created_at_ms", "modified_at_ms",
    "deleted_at_ms", "deleted_by_user_id", "rights_expires_at_ms", "indexed_at_ms", "index_attempts", "index_failed_at_ms",
    "index_failure_code",
]
TRACKING = ["scan_id", "owner_user_id", "created_at_ms", "published_at_ms", "settled_at_ms"]
TOO_MANY_PIXELS = "The image has more than 50000000 pixels: export at 150 dpi or smaller, then upload it again."


def _mod(name: str) -> Any:
    return importlib.import_module(name)


def _post(client: Any, files: list[tuple[str, bytes, str]], scope: str = UPLOAD_SCOPE, user: str = USER) -> Any:
    with identity(user, scope):
        return client.post(PATH, files=[("files", part) for part in files], headers=bearer(user))


def _strings(node: Any) -> list[str]:
    if isinstance(node, dict):
        return [s for value in node.values() for s in _strings(value)]
    if isinstance(node, list):
        return [s for value in node for s in _strings(value)]
    return [node] if isinstance(node, str) else []


# --------------------------------------------------------------------------- B2
class TestNoClientName:
    def test_control_the_pdf_key_rule_carries_the_client_name(self) -> None:
        assert quarantine_key(user_id=USER, scan_id="s", filename=NAME_MARKER).endswith(f"/s/{NAME_MARKER}")

    @pytest.mark.parametrize(("source", "flagged"), [
        ("def f(upload):\n    return upload.filename\n", True), ("def f(put, data):\n    return put(data, filename='a')\n", True),
        ("def f(form):\n    return form['filename']\n", True), ("def f(row):\n    return row(title='a')\n", True), ("def f(upload):\n    return upload.size\n", False),
    ], ids=["attribute", "keyword", "subscript", "title", "clean"])
    def test_control_the_rule_sees_a_client_file_name(self, source: str, flagged: bool) -> None:
        assert bool([v for v in violations_a1(source) if v.startswith("R11 ")]) is flagged

    def test_the_image_key_has_one_fixed_leaf(self) -> None:
        keys = _mod(f"{INGEST}.keys")
        assert keys.ORIGINAL_LEAF == "original"
        assert keys.image_quarantine_key(user_id=USER, scan_id="s") == f"quarantine/{USER}/s/original"
        assert list(inspect.signature(keys.image_quarantine_key).parameters) == ["user_id", "scan_id"]

    def test_no_image_module_ever_reads_the_client_name(self) -> None:
        modules = [m for p in PACKAGES[:2] if p.is_dir() for m in sorted(p.rglob("*.py"))]
        assert modules, "the image packages do not exist"
        assert [v for m in modules for v in violations_a1(m.read_text(), str(m.relative_to(SRC))) if v.startswith("R11 ")] == []

    def test_nothing_the_client_typed_is_answered_or_shipped(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig_a1(monkeypatch) as rig:
            answer = _post(client, [(NAME_MARKER, png(), f"image/png; name={NAME_MARKER}")])
        assert answer.status_code == 202, answer.text
        assert NAME_MARKER not in answer.text and rig.leaks(NAME_MARKER) == []
        assert [s for s in _strings(answer.json()) if "://" in s or "quarantine/" in s] == []

    def test_the_manifest_columns_are_exactly_these(self) -> None:
        table = getattr(models, "ImageItem", None)
        assert table is not None and list(table.__table__.columns.keys()) == IMAGE_ITEMS


# --------------------------------------------------------------------------- B5
async def _refusal(path: str, declared: int) -> tuple[int, dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    scope = {"type": "http", "method": "POST", "path": path, "headers": [(b"content-length", str(declared).encode())]}
    await MemoryBodyLimitMiddleware(inner)(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body or b"{}")


def _field(name: str) -> Any:
    field = Settings.model_fields.get(name)
    assert field is not None, f"no setting {name}"
    return field.default


class TestBodyCeiling:
    async def test_control_the_middleware_refuses_a_declared_oversize_today(self) -> None:
        status, _ = await _refusal("/memory/episodic", TODAY_CEILING + 1)
        assert status == 413

    def test_the_image_route_has_its_own_named_ceiling(self) -> None:
        assert _field("image_ingest_max_request_bytes") == 2 * _field("image_ingest_max_bytes") + 1048576
        assert request_body_ceiling(PATH) == _field("image_ingest_max_request_bytes") > TODAY_CEILING

    def test_the_other_memory_paths_keep_their_ceiling(self) -> None:
        assert _field("image_ingest_max_request_bytes") > 0
        assert request_body_ceiling("/memory/episodic") == TODAY_CEILING and request_body_ceiling("/memory/images-other") == TODAY_CEILING

    def test_the_file_count_has_a_default(self) -> None:
        assert _field("image_ingest_max_files") == 20

    def test_a_body_above_todays_ceiling_gets_per_item_answers(self, client: Any) -> None:
        big = png() + b"\x00" * (TODAY_CEILING + 1)
        answer = _post(client, [("a.png", png(), "image/png"), ("b.png", big, "image/png")])
        assert answer.status_code == 202, answer.text[:200]
        assert [(i["index"], i.get("code")) for i in answer.json()["items"]] == [(0, None), (1, "image_too_large")]

    async def test_above_the_image_ceiling_the_refusal_names_the_route_and_the_limit(self) -> None:
        limit = _field("image_ingest_max_request_bytes")
        status, body = await _refusal(PATH, limit + 1)
        assert status == 413 and body.get("code") == "image_request_too_large"
        assert PATH in body["message"] and str(limit) in body["message"]

    async def test_at_the_image_ceiling_the_request_passes(self) -> None:
        status, _ = await _refusal(PATH, _field("image_ingest_max_request_bytes"))
        assert status == 204


class TestConsolePath:
    def test_control_the_general_memory_proxy_never_asks_for_the_upload_scope(self) -> None:
        from bff.memory_scopes import MEMORY_SCOPES

        assert UPLOAD_SCOPE not in MEMORY_SCOPES

    def test_the_console_image_route_exchanges_for_the_upload_scope_alone(self) -> None:
        assert _mod("bff.console_images_scopes").IMAGE_INGEST_SCOPES == (UPLOAD_SCOPE,)

    def test_the_console_image_route_exists(self) -> None:
        tree = ast.parse((REPO / "bff" / "app.py").read_text())
        posts = {d.args[0].value for f in ast.walk(tree) if isinstance(f, ast.AsyncFunctionDef) for d in f.decorator_list
                 if isinstance(d, ast.Call) and ast.unparse(d.func) == "app.post" and d.args and isinstance(d.args[0], ast.Constant)}
        assert "/console/files" in posts, "the reader of the route decorators is broken"
        assert "/console/images" in posts

    def test_the_two_ceilings_are_one_number(self) -> None:
        """ADDENDUM-6: the BFF's ceiling is a policy field now. The intent is unchanged: what the
        BFF lets through to the image route by default is exactly what the memory server
        accepts by default, and never more than the BFF's general ceiling."""
        from bff import request_limits

        assert request_limits.DEFAULTS.image_request_max_bytes == _field("image_ingest_max_request_bytes")
        assert request_limits.DEFAULTS.image_request_max_bytes <= request_limits.DEFAULTS.memory_max_body_bytes


# --------------------------------------------------------------------------- S5
class TestNoDecoderInTheServer:
    def test_control_the_closure_sees_a_lazy_import(self, tmp_path: Path) -> None:
        package = tmp_path / "pkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "a.py").write_text("from pkg import b\n")
        (package / "b.py").write_text("def f():\n    from PIL import Image\n    return Image\n")
        files, third = closure([package / "a.py"], tmp_path, "pkg")
        assert decoder_sites(third) == {("pkg/b.py", "PIL")} and len(files) == 3

    def test_control_the_server_decoder_sites_are_the_three_pdf_ones(self) -> None:
        _, third = closure(sorted(SRC.rglob("*.py")), SRC.parent, "audittrace")
        assert decoder_sites(third) == PDF_DECODER_SITES

    def test_the_image_packages_exist_and_add_no_decoder_site(self) -> None:
        roots = [m for p in PACKAGES if p.is_dir() for m in sorted(p.rglob("*.py"))]
        assert {p.name for p in PACKAGES if p.is_dir()} == {"image_ingest", "memory_images", "image_store"}
        assert (PACKAGES[2] / "registry.py").is_file() and (PACKAGES[2] / "sources").is_dir()
        _, third = closure(roots, SRC.parent, "audittrace")
        assert decoder_sites(third) == PDF_DECODER_SITES

    @pytest.mark.parametrize("package", PACKAGES, ids=lambda p: p.name)
    def test_every_module_of_the_package_conforms_recursively(self, package: Path) -> None:
        modules = sorted(package.rglob("*.py")) if package.is_dir() else []
        assert modules, f"{package.name} has no modules"
        assert [v for m in modules for v in violations_a1(m.read_text(), str(m.relative_to(SRC)))] == []

    @pytest.mark.parametrize(("source", "flagged"), [
        ("async def f(store, ref):\n    with store.open_read(ref) as reader:\n        return reader.read()\n", 2),
        ("import asyncio\nasync def f(store, ref):\n    return await asyncio.to_thread(store.stat, ref)\n", 0),
        ("async def f(upload):\n    return await upload.read()\n", 0),
        ("import asyncio\nasync def f(store, ref):\n    def work():\n        return store.stat(ref)\n    return await asyncio.to_thread(work)\n", 0),
        ("def f(store, ref):\n    return store.stat(ref)\n", 0),
    ], ids=["blocking_in_async", "threaded", "awaited", "nested_sync_def", "sync_code"])
    def test_control_the_rule_sees_a_blocking_store_call_in_async_code(self, source: str, flagged: int) -> None:
        assert len([v for v in violations_a1(source) if v.startswith("R4b ")]) == flagged


# --------------------------------------------------------------------------- S6
class TestMetrics:
    def test_control_a_label_that_carries_a_name_is_seen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig_a1(monkeypatch) as rig:
            rig.meter.create_counter("audittrace_image_ingest_total").add(1, {"stage": "intake", "format": NAME_MARKER})
            assert [hit for hit in rig.leaks(NAME_MARKER) if hit.startswith("metric:")]

    def test_control_a_clean_point_is_not_a_leak(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig_a1(monkeypatch) as rig:
            rig.meter.create_counter("audittrace_image_ingest_total").add(1, {"stage": "intake", "outcome": "accepted"})
            assert rig.leaks(NAME_MARKER) == [] and len(rig.points()) == 1

    def test_control_the_rig_restores_the_root_logger_after_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import logging

        before = (logging.getLogger().level, list(logging.getLogger().handlers))
        with pytest.raises(RuntimeError), leak_rig_a1(monkeypatch):
            raise RuntimeError("boom")
        assert (logging.getLogger().level, list(logging.getLogger().handlers)) == before

    def test_the_label_values_are_closed_sets(self) -> None:
        labels = _mod(f"{INGEST}.metric_labels")
        assert (labels.LABEL_KEYS, labels.STAGES, labels.OUTCOMES, labels.TIERS, labels.FORMATS) == (LABEL_KEYS, STAGES, OUTCOMES, TIERS, FORMATS)

    @pytest.mark.parametrize("labels", [
        {"stage": "intake", "outcome": NAME_MARKER, "tier": "private", "format": "png"},
        {"stage": "intake", "outcome": "accepted", "tier": "private", "format": "png", "user": USER},
        {"stage": "intake", "outcome": "accepted", "tier": "private"},
        {"stage": "intake", "outcome": "image_too_large", "tier": "private", "format": "png"},
    ], ids=["free_text_value", "extra_key", "missing_key", "a_refusal_code_as_outcome"])
    def test_a_label_outside_the_sets_is_refused_before_it_is_recorded(self, labels: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
        metric = _mod(f"{INGEST}.metric")
        with leak_rig_a1(monkeypatch) as rig:
            monkeypatch.setattr(metric, "_ingest_total", rig.meter.create_counter("audittrace_image_ingest_total"))
            with pytest.raises(ValueError):
                metric.count_image_ingest(**labels)
            assert rig.points() == []

    def test_an_accepted_upload_is_counted_with_closed_labels_only(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        metric = _mod(f"{INGEST}.metric")
        with leak_rig_a1(monkeypatch) as rig:
            monkeypatch.setattr(metric, "_ingest_total", rig.meter.create_counter("audittrace_image_ingest_total"))
            answer = _post(client, [(NAME_MARKER, png(), "image/png")])
            points = rig.points()
        assert answer.status_code == 202 and points
        assert all(set(labels) == LABEL_KEYS for _, labels in points)
        assert {labels["outcome"] for _, labels in points} <= OUTCOMES and rig.leaks(NAME_MARKER) == []


# --------------------------------------------------------------------------- S8
class TestDeployOrder:
    def test_control_today_an_unroutable_publish_is_not_refused(self) -> None:
        source = (SRC / "services" / "scan_amqp_client.py").read_text()
        assert "mandatory" not in source

    def test_the_image_route_and_queue_are_settings_with_these_defaults(self) -> None:
        assert (_field("scan_image_routing_key"), _field("scan_image_queue")) == ("scan.image.requested", "audittrace.scan.image.requests")

    @pytest.mark.parametrize(("consumers", "status"), [(0, 503), (1, 202)])
    def test_without_a_consumer_on_the_image_queue_the_intake_refuses(self, client: Any, monkeypatch: pytest.MonkeyPatch, consumers: int, status: int) -> None:
        readiness = _mod(f"{INGEST}.readiness")

        async def count(*args: Any, **kwargs: Any) -> int:
            return consumers

        monkeypatch.setattr(readiness, "image_queue_consumers", count)
        answer = _post(client, [("a.png", png(), "image/png")])
        assert answer.status_code == status, answer.text
        assert status == 202 or answer.json().get("code") == "image_pipeline_unavailable"

    def test_an_image_envelope_uses_the_image_routing_key_never_the_document_one(self) -> None:
        route = _mod(f"{INGEST}.scan_route")
        assert route.routing_key_for("image") == _field("scan_image_routing_key")
        assert route.routing_key_for("document") == Settings().scan_request_routing_key
        with pytest.raises(ValueError):
            route.routing_key_for("video")


# --------------------------------------------------------------------------- S9
def _source(name: str, bucket: str, prefix: str = "images/") -> Any:
    return _mod("audittrace.services.image_store.sources.source").ImageSource(name=name, scheme="s3", enabled=True, params={"bucket": bucket, "prefix": prefix}, credential_ref="kv/x")


class TestRegistryBySourceName:
    def test_two_sources_of_one_scheme_live_side_by_side(self) -> None:
        registry = _mod("audittrace.services.image_store.registry").ImageStoreRegistry()
        first, second = registry.add(_source("pilot-s3", "memory-shared")), registry.add(_source("archive-s3", "archive"))
        assert registry.for_source("pilot-s3") is first and registry.for_source("archive-s3") is second and first is not second

    def test_a_source_name_registers_once(self) -> None:
        registry = _mod("audittrace.services.image_store.registry").ImageStoreRegistry()
        registry.add(_source("pilot-s3", "memory-shared"))
        with pytest.raises(ValueError):
            registry.add(_source("pilot-s3", "archive"))

    def test_a_uri_resolves_to_the_one_source_that_owns_its_bucket_and_prefix(self) -> None:
        registry = _mod("audittrace.services.image_store.registry").ImageStoreRegistry()
        first, second = registry.add(_source("pilot-s3", "memory-shared")), registry.add(_source("archive-s3", "archive"))
        assert registry.for_uri("s3://memory-shared/images/a/clean.png") is first and registry.for_uri("s3://archive/images/a/clean.png") is second

    @pytest.mark.parametrize("uri", ["s3://other-bucket/images/a.png", "s3://memory-shared/episodic/a.png", "s3://memory-shared/images/../policy/x", "sharepoint://site/a.png"])
    def test_a_uri_no_source_owns_is_refused(self, uri: str) -> None:
        registry = _mod("audittrace.services.image_store.registry").ImageStoreRegistry()
        registry.add(_source("pilot-s3", "memory-shared"))
        with pytest.raises(_mod("audittrace.services.image_store.abstract.errors").ImageStoreRefused):
            registry.for_uri(uri)


# --------------------------------------------------------------------------- S10 and S12
class TestTrackingAndJanitor:
    def test_control_the_pdf_tracking_table_has_no_owner_column(self) -> None:
        assert "owner_user_id" not in models.MemoryItem.__table__.columns

    def test_the_tracking_table_is_exactly_these_columns(self) -> None:
        table = getattr(models, "ImageScanTracking", None)
        assert table is not None and table.__tablename__ == "image_scan_tracking"
        assert list(table.__table__.columns.keys()) == TRACKING

    def test_the_verdict_consumer_binds_the_owner_it_read_from_tracking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settle = _mod(f"{INGEST}.settle")
        order: list[str] = []
        monkeypatch.setattr(settle, "owner_of", lambda session, scan_id: order.append("owner_of") or USER)
        monkeypatch.setattr(settle, "set_current_user_id", lambda user: order.append(f"bind:{user}"))
        monkeypatch.setattr(settle, "update_image_row", lambda session, verdict: order.append("update") or 1)
        assert settle.settle_image_verdict(object(), _mod(f"{INGEST}.verdict").ImageVerdict.refused("s", "image_decode_failed")) == 1
        assert order == ["owner_of", f"bind:{USER}", "update"]

    def test_a_verdict_for_an_unknown_scan_changes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settle = _mod(f"{INGEST}.settle")
        called: list[str] = []
        monkeypatch.setattr(settle, "owner_of", lambda session, scan_id: None)
        monkeypatch.setattr(settle, "update_image_row", lambda session, verdict: called.append("update") or 1)
        assert settle.settle_image_verdict(object(), _mod(f"{INGEST}.verdict").ImageVerdict.refused("s", "image_decode_failed")) == 0
        assert called == []

    def test_the_janitor_deletes_the_two_fixed_staged_names(self) -> None:
        janitor = _mod(f"{INGEST}.staging_janitor")
        assert janitor.staged_keys("s") == ("images-staging/s/clean", "images-staging/s/thumbnail")
        assert _field("image_ingest_staging_grace_seconds") == 3600

    def test_the_renditions_are_closed_and_never_the_original(self) -> None:
        assert _mod("audittrace.services.image_store.abstract.renditions").RENDITIONS == ("clean", "thumbnail")


# --------------------------------------------------------------------------- S11
class TestPinnedWording:
    def test_control_the_pdf_status_route_needs_no_scope(self, app: Any) -> None:
        assert "/memory/upload/status" in app.openapi()["paths"]

    def test_the_owner_reads_the_row_with_no_scope_and_nobody_else_can_tell_it_exists(self, client: Any) -> None:
        answer = _post(client, [("a.png", png(), "image/png")])
        assert answer.status_code == 202, answer.text
        image_id = answer.json()["items"][0]["image_id"]
        with identity(USER, ""):
            mine = client.get(f"{PATH}/{image_id}", headers=bearer(USER))
        with identity(OTHER, "memory:corpus:semantic:read audittrace:audit"):
            theirs = client.get(f"{PATH}/{image_id}", headers=bearer(OTHER))
            absent = client.get(f"{PATH}/00000000-0000-4000-8000-00000000dead", headers=bearer(OTHER))
        assert (mine.status_code, theirs.status_code, absent.status_code) == (200, 404, 404)
        assert theirs.json() == absent.json() and "title" not in mine.json()

    @pytest.mark.parametrize(("claimed", "code"), [("application/octet-stream", None), ("", None), ("image/png", None), ("image/jpeg", "image_type_mismatch"), ("text/plain", "image_type_mismatch")])
    def test_which_claimed_type_is_a_mismatch(self, client: Any, claimed: str, code: str | None) -> None:
        answer = _post(client, [("a.png", png(), claimed)])
        assert answer.status_code == (202 if code is None else 422), answer.text
        assert answer.json()["items"][0].get("code") == code

    def test_the_too_many_pixels_message_is_this_text(self) -> None:
        messages = _mod(f"{INGEST}.refusal_messages")
        assert messages.message_for("image_too_many_pixels", max_pixels=_field("image_ingest_max_pixels")) == TOO_MANY_PIXELS
        assert "export at 150 dpi or smaller" in TOO_MANY_PIXELS
