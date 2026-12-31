"""IR-1: the builder's tests of the verdict, janitor, storage and route paths.

The ratified files pin the contract; these exercise what they leave out. Every test
states what breaks it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from audittrace import config, dependencies
from audittrace.db.models import ImageItem, ImageScanTracking
from audittrace.memory_body_limit_middleware import MemoryBodyLimitMiddleware
from audittrace.routes.image_ingest_policy import _require_admin
from audittrace.services.image_ingest import (
    audit_row,
    gates,
    intake_rows,
    limits,
    policy,
    readiness,
    rendition_copy,
    settle,
)
from audittrace.services.image_ingest.audit_not_stored import AuditNotStoredError
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.formats import sniff
from audittrace.services.image_ingest.staging_janitor import StagingJanitor
from audittrace.services.image_ingest.verdict import ImageVerdict
from audittrace.services.image_ingest.verdict_apply import ImageVerdictApplier
from audittrace.services.image_store.abstract import layout
from audittrace.services.image_store.abstract.errors import ImageStoreRefused
from audittrace.services.image_store.abstract.image_not_found_error import (
    ImageNotFoundError,
)
from audittrace.services.image_store.memory.memory_image_store_factory import (
    MemoryImageStoreFactory,
)
from audittrace.services.image_store.registry import ImageStoreRegistry
from audittrace.services.image_store.s3.lazy_provider import LazyProvider
from audittrace.services.image_store.s3.s3_image_store_factory import (
    S3ImageStoreFactory,
)
from audittrace.services.image_store.s3.staged_objects import StagedObjects
from audittrace.services.image_store.sources.schema import ImageSourcesSchema
from audittrace.services.image_store.sources.source import ImageSource
from audittrace.services.memory_keys import InvalidPrivateSubjectError
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.snapshot import ConfigSnapshot
from audittrace.services.scan_request_publisher import (
    ScanRequestEnvelope,
    ScanRequestPublisher,
)
from audittrace.services.scan_verdict_consumer import ScanVerdictConsumer
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import OTHER, PATH, UPLOAD_SCOPE, USER, png
from tests._image_store_families import DictProvider

CLEAN, THUMB = b"clean-bytes", b"thumb-bytes"
PILOT = {
    "version": 1,
    "enabled": True,
    "accepted_formats": ["png", "jpeg"],
    "keep_original": True,
    "corpus_max_items": 5,
    "private_max_items_per_owner": 5,
}


@pytest.fixture(autouse=True)
def _settings_reread() -> Any:
    """The environment edits of a test never outlive it in the settings cache."""
    yield
    config.get_settings.cache_clear()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sessions() -> Any:
    return dependencies.get_postgres_factory().get_session_factory()


async def _seed(
    image_id: str, *, state: str = "pending_scan", created: int = 1
) -> None:
    async with _sessions()() as session:
        session.add(
            ImageItem(
                id=image_id,
                owner_user_id=USER,
                tier="private",
                state=state,
                sources_outcome="missing",
                sha256_original="a" * 64,
                bytes_original=1,
                created_at_ms=created,
                modified_at_ms=created,
                index_attempts=0,
            )
        )
        await session.flush()
        session.add(
            ImageScanTracking(
                scan_id=image_id, owner_user_id=USER, created_at_ms=created
            )
        )
        await session.commit()


async def _row(image_id: str) -> Any:
    async with _sessions()() as session:
        return await session.get(ImageItem, image_id)


@pytest.fixture
def staged(app: Any) -> tuple[DictProvider, StagedObjects]:
    provider = DictProvider()
    for name, data in (("clean", CLEAN), ("thumbnail", THUMB)):
        provider.objects[("shared", f"images-staging/i1/{name}")] = (data, None)
    return provider, StagedObjects(provider, "shared")


def _applier(staged_objects: Any, factory: Any = None) -> ImageVerdictApplier:
    return ImageVerdictApplier(
        session_factory=_sessions(),
        staged=staged_objects,
        store_factory=factory or MemoryImageStoreFactory(),
        max_bytes=1000,
    )


def _clean_payload(**over: Any) -> dict[str, Any]:
    block = {
        "outcome": "sanitised",
        "detected_format": "png",
        "clean_format": "png",
        "width": 4,
        "height": 3,
        "sha256_original": "a" * 64,
        "sha256_clean": _sha(CLEAN),
        "sha256_thumbnail": _sha(THUMB),
        "phash": "0" * 16,
        "warnings": ["cmyk_converted"],
    }
    block.update(over)
    return {"scan_id": "i1", "kind": "clean", "image": block}


class TestVerdictApply:
    async def test_a_clean_verdict_moves_both_renditions_and_deletes_the_staged_pair(
        self, staged: tuple[DictProvider, StagedObjects]
    ) -> None:
        """Breaks if the renditions are not stored, or the staged pair survives."""
        provider, objects = staged
        factory = MemoryImageStoreFactory()
        await _seed("i1")
        assert await _applier(objects, factory).apply(_clean_payload()) is True
        row = await _row("i1")
        assert (row.state, row.width, row.bytes_clean) == ("stored", 4, len(CLEAN))
        assert json.loads(row.warnings) == ["cmyk_converted"]
        assert row.source_uri.endswith("images/i1/clean.png")
        store = factory.create_store()
        locator = factory.create_locator()
        thumb = locator.locate(
            image_id="i1",
            tier="private",
            owner=USER,
            rendition="thumbnail",
            extension="jpg",
        )
        with store.open_read(thumb) as reader:
            assert reader.read() == THUMB
        assert provider.objects == {}
        async with _sessions()() as session:
            tracking = await session.get(ImageScanTracking, "i1")
        assert tracking.settled_at_ms is not None

    @pytest.mark.parametrize(
        "over",
        [
            {"sha256_clean": "f" * 64},
            {"sha256_thumbnail": "f" * 64},
            {"clean_format": "bmp"},
        ],
        ids=["clean_hash", "thumbnail_hash", "format"],
    )
    async def test_a_verdict_that_does_not_match_the_staged_bytes_stores_nothing(
        self, staged: tuple[DictProvider, StagedObjects], over: dict[str, str]
    ) -> None:
        """Breaks if the hash equality is dropped: the object would be stored."""
        factory = MemoryImageStoreFactory()
        await _seed("i1")
        await _applier(staged[1], factory).apply(_clean_payload(**over))
        row = await _row("i1")
        assert (row.state, row.source_uri) == ("scan_failed", None)
        assert factory._objects == {}

    @pytest.mark.parametrize(
        ("payload", "state", "code"),
        [
            ({"kind": "rejected"}, "rejected_malware", None),
            ({"kind": "scan_failed"}, "scan_failed", None),
            ({"kind": "clean", "image": None}, "scan_failed", None),
            (
                {
                    "kind": "clean",
                    "image": {"outcome": "refused", "code": "image_too_many_pixels"},
                },
                "refused",
                "image_too_many_pixels",
            ),
            (
                {"kind": "clean", "image": {"outcome": "refused", "code": "made_up"}},
                "refused",
                "image_decode_failed",
            ),
            (
                {
                    "kind": "clean",
                    "image": {
                        "outcome": "refused",
                        "code": "image_pipeline_unavailable",
                    },
                },
                "failed",
                "image_pipeline_unavailable",
            ),
        ],
        ids=[
            "malware",
            "scan_failed",
            "no_block",
            "refused",
            "unknown_code",
            "unavailable",
        ],
    )
    async def test_every_other_verdict_ends_in_its_state(
        self,
        staged: tuple[DictProvider, StagedObjects],
        payload: dict[str, Any],
        state: str,
        code: str | None,
    ) -> None:
        await _seed("i1")
        await _applier(staged[1]).apply({"scan_id": "i1", **payload})
        row = await _row("i1")
        assert (row.state, row.refusal_code) == (state, code)

    async def test_an_unknown_scan_is_not_ours(
        self, staged: tuple[DictProvider, StagedObjects]
    ) -> None:
        assert (
            await _applier(staged[1]).apply({"scan_id": "nope", "kind": "clean"})
            is False
        )

    async def test_a_redelivery_or_a_janitor_failure_is_never_overwritten(
        self, staged: tuple[DictProvider, StagedObjects]
    ) -> None:
        """Breaks if the state filter goes: a failed row would become stored and pass the cap."""
        provider, objects = staged
        await _seed("i1", state="failed")
        assert await _applier(objects).apply(_clean_payload()) is True
        assert (await _row("i1")).state == "failed" and provider.objects == {}

    async def test_without_an_audit_row_the_row_is_not_moved(
        self,
        staged: tuple[DictProvider, StagedObjects],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def refuse(*args: Any, **kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(audit_row, "write_row", refuse)
        await _seed("i1")
        with pytest.raises(AuditNotStoredError):
            await _applier(staged[1]).apply(_clean_payload())
        assert (await _row("i1")).state == "pending_scan"

    async def test_the_consumer_hands_an_image_verdict_to_the_applier_only(
        self, app: Any
    ) -> None:
        seen: list[str] = []

        class _Images:
            async def apply(self, payload: dict[str, Any]) -> bool:
                seen.append(payload["scan_id"])
                return True

        consumer = ScanVerdictConsumer(
            settings=config.get_settings(),
            session_factory=_sessions(),
            images=_Images(),
        )
        await consumer._apply_verdict({"scan_id": "img", "kind": "clean"})
        assert seen == ["img"]


class TestJanitor:
    async def test_an_abandoned_scan_is_failed_and_its_staged_objects_deleted(
        self, staged: tuple[DictProvider, StagedObjects]
    ) -> None:
        """Breaks if the grace window or the state filter is dropped."""
        provider, objects = staged
        await _seed("i1", created=1_000)
        await _seed("young", created=10_000_000_000_000)
        janitor = StagingJanitor(
            session_factory=_sessions(),
            staged=objects,
            grace_seconds=1,
            interval_seconds=0,
        )
        assert await janitor.sweep_once(now_ms=1_000_000) == 1
        row = await _row("i1")
        assert (row.state, row.refusal_code) == ("failed", "image_pipeline_unavailable")
        assert provider.objects == {} and (await _row("young")).state == "pending_scan"
        assert await janitor.sweep_once(now_ms=1_000_000) == 0

    async def test_a_failing_sweep_does_not_stop_the_loop(
        self, app: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        janitor = StagingJanitor(
            session_factory=None, staged=None, grace_seconds=1, interval_seconds=0
        )
        calls = []

        async def sweep(now_ms: int | None = None) -> int:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database down")
            raise asyncio.CancelledError

        monkeypatch.setattr(janitor, "sweep_once", sweep)
        with pytest.raises(asyncio.CancelledError):
            await janitor.run()
        assert len(calls) == 2


class TestSettleAndRows:
    async def test_an_unknown_scan_has_no_owner(self, app: Any) -> None:
        async with _sessions()() as session:
            assert await session.run_sync(settle.owner_of, "none") is None

    async def test_failing_a_pending_row_settles_it(self, app: Any) -> None:
        await _seed("i1")
        await intake_rows.fail(_sessions(), ["i1"])
        assert (await _row("i1")).state == "failed"

    async def test_a_checked_refusal_reserves_no_place(self, app: Any) -> None:
        files = [CheckedFile(0, "image_empty")]
        await intake_rows.reserve(
            _sessions(),
            files,
            tier="private",
            user_id=USER,
            policy=policy.effective(
                ConfigSnapshot(
                    "valid",
                    policy.ImageIngestPolicySchema().parse(PILOT),
                    "0" * 64,
                    None,
                )
            ),
            source_fields={"sources_outcome": "missing"},
            trace_id=None,
        )
        assert files[0].image_id is None


class TestStorageEdges:
    def test_the_staged_reader_reads_only_the_staging_prefix(self) -> None:
        """Breaks if the prefix check goes: a quarantined object could be read."""
        objects = StagedObjects(DictProvider(), "shared")
        for key in ("quarantine/u/s/original", "images-staging/../episodic/x"):
            with pytest.raises(ImageStoreRefused):
                objects.read(key, 10)
        with pytest.raises(ImageNotFoundError):
            objects.read("images-staging/s/clean", 10)
        objects.delete("images-staging/s/clean")

    def test_a_staged_object_over_the_bound_is_refused_not_truncated(self) -> None:
        provider = DictProvider()
        provider.objects[("shared", "images-staging/s/clean")] = (b"abcdef", None)
        objects = StagedObjects(provider, "shared")
        assert objects.read("images-staging/s/clean", 6) == b"abcdef"
        with pytest.raises(ImageStoreRefused):
            objects.read("images-staging/s/clean", 5)

    def test_an_unknown_clean_format_copies_nothing(self) -> None:
        assert (
            rendition_copy.copy_renditions(
                None,
                None,
                image_id="i",
                tier="private",
                owner=USER,
                clean_format="bmp",
                sha256_clean="",
                sha256_thumbnail="",
                limit=1,
            )
            is None
        )

    def test_an_unknown_source_name_is_refused(self) -> None:
        with pytest.raises(ImageStoreRefused):
            ImageStoreRegistry().for_source("nope")

    def test_a_memory_store_refuses_a_short_stream(self) -> None:
        import io

        factory = MemoryImageStoreFactory()
        ref = factory.create_locator().locate(
            image_id="i", tier="corpus", owner="o", rendition="clean", extension="png"
        )
        with io.BytesIO(b"ab") as stream, pytest.raises(ValueError):
            factory.create_store().write(
                ref, stream, length=3, content_type="image/png"
            )
        assert factory.create_locator().format(ref) == ref.uri

    @pytest.mark.parametrize(
        ("over", "ok"),
        [
            ({"name": ""}, False),
            ({"scheme": 3}, False),
            ({"enabled": "yes"}, False),
            ({"params": []}, False),
            ({"credential_ref": ""}, False),
            ({"params": {}}, True),
        ],
    )
    def test_each_field_of_a_source_is_checked(
        self, over: dict[str, Any], ok: bool
    ) -> None:
        entry = {
            "name": "a",
            "scheme": "s3",
            "enabled": True,
            "params": {"bucket": "b", "prefix": "p/"},
            "credential_ref": "kv/a",
            **over,
        }
        schema = ImageSourcesSchema(known_schemes=frozenset({"s3"}))
        document = {"version": 1, "sources": [entry]}
        if ok:
            assert schema.parse(document) == (ImageSource("a", "s3", True, {}, "kv/a"),)
        else:
            with pytest.raises(SchemaError):
                schema.parse(document)

    @pytest.mark.parametrize(
        ("data", "kind"),
        [
            (b"\x00\x00\x00\x18ftypavif", "avif"),
            (b"\x00\x00\x00\x18ftypzzzz", "unknown"),
            (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp"),
            (b"II*\x00", "tiff"),
            (b"BM\x00", "bmp"),
            (b"\xef\xbb\xbf <svg>", "svg"),
            (b"%!PS", "postscript"),
        ],
    )
    def test_the_other_kinds(self, data: bytes, kind: str) -> None:
        assert sniff(data) == kind


class _Declared:
    def __init__(self, count: int) -> None:
        self.declaration_result = type("R", (), {"consumer_count": count})()


class TestReadiness:
    async def test_without_a_broker_url_there_is_no_consumer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUDITTRACE_SCAN_PIPELINE_ENABLED", "false")
        config.get_settings.cache_clear()
        assert await readiness.image_queue_consumers() == 0

    @pytest.mark.parametrize(("count", "fails"), [(3, False), (0, True)])
    async def test_the_count_is_a_passive_declare_and_any_failure_is_zero(
        self, monkeypatch: pytest.MonkeyPatch, count: int, fails: bool
    ) -> None:
        """Breaks if the declare stops being passive: the queue would be created."""
        import aio_pika

        declared: list[tuple[str, bool]] = []

        class _Channel:
            async def declare_queue(self, name: str, passive: bool) -> _Declared:
                declared.append((name, passive))
                return _Declared(count)

        class _Connection(contextlib.AbstractAsyncContextManager):
            async def __aexit__(self, *args: Any) -> None:
                return None

            def channel(self) -> Any:
                @contextlib.asynccontextmanager
                async def opened() -> Any:
                    yield _Channel()

                return opened()

        async def connect(url: str) -> _Connection:
            if fails:
                raise ConnectionError("broker down")
            return _Connection()

        monkeypatch.setenv("AUDITTRACE_SCAN_PIPELINE_ENABLED", "true")
        monkeypatch.setenv("AUDITTRACE_SCAN_AMQP_URL", "amqp://unit.invalid/")
        config.get_settings.cache_clear()
        monkeypatch.setattr(aio_pika, "connect", connect)
        assert await readiness.image_queue_consumers() == count
        assert declared == ([] if fails else [("audittrace.scan.image.requests", True)])


class TestPublisher:
    async def test_an_image_publish_marks_the_tracking_row(self, app: Any) -> None:
        sent: list[dict[str, Any]] = []

        class _Amqp:
            async def publish_scan_request(self, payload: dict[str, Any]) -> None:
                sent.append(payload)

        await _seed("i1")
        publisher = ScanRequestPublisher(
            amqp_client=_Amqp(), queue=asyncio.Queue(), session_factory=_sessions()
        )
        await publisher._publish_one(
            ScanRequestEnvelope(
                scan_id="i1",
                user_id=USER,
                trace_id="",
                object_uri="s3://b/k",
                object_sha256="0" * 64,
                size_bytes=1,
                claimed_content_type="image/png",
                traceparent="",
                pipeline="image",
                keep_original=True,
            )
        )
        assert (sent[0]["pipeline"], sent[0]["keep_original"]) == ("image", True)
        async with _sessions()() as session:
            tracking = await session.get(ImageScanTracking, "i1")
        assert tracking.published_at_ms is not None


# ---------------------------------------------------------------------- routes
@pytest.fixture
def open_intake(monkeypatch: pytest.MonkeyPatch) -> DictProvider:
    """The pilot policy, a consumer and an in-memory object store."""
    value = policy.ImageIngestPolicySchema().parse(PILOT)
    in_force = policy.effective(ConfigSnapshot("valid", value, "0" * 64, None))

    async def current(*, fresh: bool = False) -> Any:
        return in_force

    async def consumers() -> int:
        return 1

    provider = DictProvider()
    monkeypatch.setattr(policy, "current", current)
    monkeypatch.setattr(readiness, "image_queue_consumers", consumers)
    monkeypatch.setattr(
        dependencies, "_create_object_storage_provider", lambda settings: provider
    )
    return provider


def _post(client: Any) -> Any:
    with identity(USER, UPLOAD_SCOPE):
        return client.post(
            PATH, files=[("files", ("a.png", png(), "image/png"))], headers=bearer(USER)
        )


class TestIntakeFailures:
    def test_a_store_that_refuses_the_original_fails_the_item(
        self, client: Any, open_intake: DictProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*args: Any, **kwargs: Any) -> None:
            raise OSError("store down")

        monkeypatch.setattr(open_intake, "staged_put", refuse)
        answer = _post(client)
        assert answer.status_code == 503, answer.text
        item = answer.json()["items"][0]
        assert (item["status"], item["code"]) == (
            "failed",
            "image_pipeline_unavailable",
        )

    def test_without_the_audit_row_nothing_is_answered_or_enqueued(
        self, client: Any, open_intake: DictProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if the row is written after the enqueue, or its failure ignored."""

        async def refuse(*args: Any, **kwargs: Any) -> bool:
            return False

        queue: asyncio.Queue[Any] = asyncio.Queue()
        client.app.state.scan_queue = queue
        monkeypatch.setattr(audit_row, "write_row", refuse)
        answer = _post(client)
        assert answer.status_code == 503 and "items" not in answer.json()
        assert queue.empty()

    def test_an_accepted_image_is_quarantined_and_enqueued_on_the_image_pipeline(
        self, client: Any, open_intake: DictProvider
    ) -> None:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        client.app.state.scan_queue = queue
        answer = _post(client)
        assert answer.status_code == 202, answer.text
        image_id = answer.json()["items"][0]["image_id"]
        envelope = queue.get_nowait()
        assert (envelope.pipeline, envelope.keep_original, envelope.scan_id) == (
            "image",
            True,
            image_id,
        )
        assert envelope.object_uri.endswith(f"quarantine/{USER}/{image_id}/original")
        ((_, key),) = open_intake.objects
        assert key == f"quarantine/{USER}/{image_id}/original"

    def test_the_owner_sees_the_warnings_of_a_row(
        self, client: Any, open_intake: DictProvider
    ) -> None:
        image_id = _post(client).json()["items"][0]["image_id"]
        with identity(USER, ""):
            row = client.get(f"{PATH}/{image_id}", headers=bearer(USER)).json()
        with identity(OTHER, ""):
            other = client.get(f"{PATH}/{image_id}", headers=bearer(OTHER))
        assert (row["warnings"], row["state"], other.status_code) == (
            [],
            "pending_scan",
            404,
        )


class TestPolicyRoute:
    ROUTE = "/system/image-ingest/policy"

    def _admin(self, client: Any, method: str, **kwargs: Any) -> Any:
        with identity(USER, "audittrace:admin"):
            return client.request(method, self.ROUTE, headers=bearer(USER), **kwargs)

    def test_the_policy_in_force_is_read(
        self, client: Any, open_intake: DictProvider
    ) -> None:
        body = self._admin(client, "GET").json()
        assert (body["enabled"], body["corpus_max_items"]) == (True, 5)

    def test_no_bearer_token_is_401(self, client: Any) -> None:
        assert client.get(self.ROUTE).status_code == 401

    @pytest.mark.parametrize("body", [b"{not json", b'{"version": 1}'])
    def test_a_document_that_is_not_valid_is_400_and_not_stored(
        self, client: Any, open_intake: DictProvider, body: bytes
    ) -> None:
        with identity(USER, "audittrace:admin"):
            answer = client.put(self.ROUTE, content=body, headers=bearer(USER))
        assert answer.status_code == 400 and open_intake.objects == {}

    def test_a_store_failure_after_the_row_is_503(
        self, client: Any, open_intake: DictProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*args: Any, **kwargs: Any) -> None:
            raise OSError("store down")

        monkeypatch.setattr(open_intake, "put_object", refuse)
        answer = self._admin(client, "PUT", json=PILOT)
        assert answer.status_code == 503
        assert answer.json()["code"] == "image_ingest_policy_store_failed"


class TestRequestGate:
    async def test_a_framework_answer_after_the_deadline_is_replaced_by_408(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The framework turns a failed body read into its own 400; the gate answers 408."""
        monkeypatch.setenv("AUDITTRACE_IMAGE_INGEST_BODY_TIMEOUT_SECONDS", "0")
        config.get_settings.cache_clear()
        statuses: list[int] = []

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            with contextlib.suppress(TimeoutError):
                await receive()
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def never() -> dict[str, Any]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        scope = {"type": "http", "method": "POST", "path": PATH, "headers": []}
        await asyncio.wait_for(MemoryBodyLimitMiddleware(inner)(scope, never, send), 30)
        assert statuses == [408]

    async def test_after_the_body_later_receives_are_not_timed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        messages = [
            {"type": "http.request", "body": b"x", "more_body": False},
            {"type": "http.disconnect"},
        ]

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            seen.append((await receive())["type"])
            seen.append((await receive())["type"])

        async def receive() -> dict[str, Any]:
            return messages.pop(0)

        async def send(message: dict[str, Any]) -> None:
            return None

        scope = {"type": "http", "method": "POST", "path": PATH, "headers": []}
        await MemoryBodyLimitMiddleware(inner)(scope, receive, send)
        assert seen == ["http.request", "http.disconnect"]


class TestWiring:
    async def test_the_services_are_built_over_the_deployments_storage(
        self, app: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from audittrace.services.image_wiring import build_image_services

        provider = DictProvider()
        monkeypatch.setattr(
            dependencies, "_create_object_storage_provider", lambda settings: provider
        )
        applier, janitor = build_image_services(config.get_settings(), _sessions())
        assert await applier.apply({"scan_id": "none", "kind": "clean"}) is False
        assert await janitor.sweep_once() == 0

    def test_the_downgrade_and_upgrade_of_the_image_revision_run_on_sqlite(
        self, tmp_path: Any
    ) -> None:
        """Breaks if the revision cannot build or drop its tables, or the guard is gone."""
        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        revision = importlib.import_module(
            "audittrace.migrations.versions.044_create_image_items_and_scan_tracking"
        )
        engine = sa.create_engine(f"sqlite:///{tmp_path}/m.db")
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
                connection.execute(
                    sa.text(
                        "INSERT INTO image_items (id, owner_user_id, state, sources_outcome,"
                        " sha256_original, bytes_original, created_at_ms, modified_at_ms)"
                        " VALUES ('a', 'u', 'stored', 'missing', 'h', 1, 1, 1)"
                    )
                )
                with pytest.raises(RuntimeError, match="downgrade refused"):
                    revision.downgrade()
                connection.execute(sa.text("DELETE FROM image_items"))
                revision.downgrade()
            assert sa.inspect(connection).get_table_names() == []
        engine.dispose()


class TestAbsentRows:
    async def test_no_tracking_row_is_left_without_its_image(self, app: Any) -> None:
        async with _sessions()() as session:
            assert (await session.execute(select(ImageScanTracking))).all() == []

    def test_a_refusal_verdict_names_its_state(self) -> None:
        assert ImageVerdict.refused("s", "image_decode_failed").state == "refused"


class TestSmallSeams:
    async def test_on_postgres_the_count_takes_the_advisory_lock_first(self) -> None:
        """Breaks if the lock goes: two intakes could both see the last free place."""
        statements: list[tuple[str, Any]] = []

        class _Result:
            def scalar_one(self) -> int:
                return 4

        class _Session:
            def get_bind(self) -> Any:
                return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

            async def execute(self, query: Any, params: Any = None) -> _Result:
                statements.append((str(query), params))
                return _Result()

        assert await limits.count_live(_Session(), "private", "u") == 4
        assert statements[0] == (
            "SELECT pg_advisory_xact_lock(hashtext(:scope))",
            {"scope": "image_ingest:private:u"},
        )
        statements.clear()
        await limits.count_live(_Session(), "corpus", "u")
        assert statements[0][1] == {"scope": "image_ingest:corpus"}

    async def test_one_gate_per_loop_and_its_waiters_are_counted(self) -> None:
        first = gates.intake_gate(1)
        assert gates.intake_gate(1) is first and gates.waiting_now() == 0

    def test_the_provider_is_built_at_the_first_use_and_once(self) -> None:
        built: list[int] = []

        def create() -> Any:
            built.append(1)
            return SimpleNamespace(value=7)

        provider = LazyProvider(create)
        assert built == []
        assert (provider.value, provider.value, built) == (7, 7, [1])

    def test_an_owner_that_cannot_make_a_key_is_refused(self) -> None:
        with pytest.raises(InvalidPrivateSubjectError):
            layout.object_key(
                image_id="i",
                tier="private",
                owner="../x",
                rendition="clean",
                extension="png",
            )


def test_the_migration_revokes_delete_on_image_items_from_the_app_role() -> None:
    """Breaks if the statement goes: the application role could delete manifest rows."""
    revision = importlib.import_module(
        "audittrace.migrations.versions.044_create_image_items_and_scan_tracking"
    )
    assert "REVOKE DELETE ON image_items FROM audittrace_app" in (
        revision._APP_ROLE_GRANTS
    )


class TestCallerAndProviderBranches:
    def test_the_route_checks_the_admin_scope_itself(self) -> None:
        """Defence in depth behind ``validate_jwt``: it breaks if the check goes."""
        request = SimpleNamespace(headers={"authorization": "Bearer x"})
        caller = SimpleNamespace(is_admin=False, scopes=[UPLOAD_SCOPE])
        with pytest.raises(HTTPException) as refused:
            _require_admin(request, caller)  # type: ignore[arg-type]
        assert refused.value.status_code == 403

    def test_a_registered_provider_is_the_one_used(
        self, app: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = DictProvider()
        monkeypatch.setitem(
            dependencies.container._instances, "object_storage", provider
        )
        assert S3ImageStoreFactory.from_settings().provider is provider
