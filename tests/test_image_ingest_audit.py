"""IR-1 review r1: every ingest outcome leaves its audit row, and reads are audited.

Every test reads the stored ``interactions`` rows (no spy on the writer). Each says
what breaks it.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select

from audittrace.db.models import InteractionRecord
from audittrace.services.image_ingest import (
    audit_row,
    limits,
    metric,
    policy,
    readiness,
)
from audittrace.services.image_ingest.staging_janitor import StagingJanitor
from audittrace.services.image_ingest.verdict import ImageVerdict
from audittrace.services.image_ingest.verdict_apply import ImageVerdictApplier
from audittrace.services.image_store.memory.memory_image_store_factory import (
    MemoryImageStoreFactory,
)
from audittrace.services.image_store.s3.staged_objects import StagedObjects
from audittrace.services.runtime_config.snapshot import ConfigSnapshot
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import (
    CORPUS_IMAGE_SCOPE,
    OTHER,
    PATH,
    SVG,
    UPLOAD_SCOPE,
    USER,
    png,
)
from tests._image_ingest_rig_a1 import leak_rig_a1
from tests._image_store_families import DictProvider
from tests.test_images_builder import (
    PILOT,
    _clean_payload,
    _row,
    _seed,
    _sessions,
    staged,  # noqa: F401 - fixture
)


async def _rows(event_class: str = "image_ingest") -> list[InteractionRecord]:
    query = select(InteractionRecord).where(
        InteractionRecord.event_class == event_class
    )
    async with _sessions()() as session:
        return list((await session.execute(query)).scalars())


def _stored_rows(client: Any, event_class: str = "image_ingest") -> list[Any]:
    assert client.portal is not None
    return list(client.portal.call(_rows, event_class))


def _upload(
    client: Any,
    files: list[tuple[str, bytes, str]] | None = None,
    scope: str = UPLOAD_SCOPE,
    **params: str,
) -> Any:
    parts = [("files", f) for f in files or [("a.png", png(), "image/png")]]
    with identity(USER, scope):
        return client.post(PATH, files=parts, params=params, headers=bearer(USER))


def _disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    value = policy.ImageIngestPolicySchema().parse({**PILOT, "enabled": False})
    in_force = policy.effective(ConfigSnapshot("valid", value, "0" * 64, None))

    async def current(*, fresh: bool = False) -> Any:
        return in_force

    monkeypatch.setattr(policy, "current", current)


def _no_consumer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def consumers() -> int:
        return 0

    monkeypatch.setattr(readiness, "image_queue_consumers", consumers)


REFUSALS = [
    pytest.param(_disabled, {}, UPLOAD_SCOPE, 1, 503, "image_ingest_disabled", id="disabled"),
    pytest.param(None, {}, UPLOAD_SCOPE, 21, 413, "image_too_many_files", id="too_many_files"),
    pytest.param(_no_consumer, {}, UPLOAD_SCOPE, 1, 503, "image_pipeline_unavailable", id="no_consumer"),
    pytest.param(None, {"tier": "public"}, UPLOAD_SCOPE, 1, 400, "image_bad_tier", id="bad_tier"),
    pytest.param(None, {}, "memory:episodic:write", 1, 403, "image_scope_missing", id="no_private_scope"),
    pytest.param(None, {"tier": "corpus"}, UPLOAD_SCOPE, 1, 403, "image_scope_missing", id="no_corpus_scope"),
]  # fmt: skip


class TestRequestRefusals:
    @pytest.mark.parametrize(
        ("setup", "params", "scope", "count", "status", "failure"), REFUSALS
    )
    def test_a_refused_request_writes_exactly_one_failed_row(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        setup: Any,
        params: dict[str, str],
        scope: str,
        count: int,
        status: int,
        failure: str,
    ) -> None:
        """Breaks if the route refuses without writing, or writes a row per file."""
        if setup:
            setup(monkeypatch)
        files = [(f"{i}.png", png(), "image/png") for i in range(count)]
        answer = _upload(client, files, scope, **params)
        assert answer.status_code == status, answer.text
        (row,) = _stored_rows(client)
        assert (row.status, row.failure_class, row.user_id) == ("failed", failure, USER)

    @pytest.mark.parametrize(
        ("scope", "params"),
        [(UPLOAD_SCOPE, {"tier": "public"}), ("memory:episodic:write", {})],
    )
    def test_a_refusal_whose_row_cannot_be_stored_is_503(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        scope: str,
        params: dict[str, str],
    ) -> None:
        """Breaks if a refusal is answered without its row."""

        async def refuse(*args: Any, **kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(audit_row, "write_row", refuse)
        answer = _upload(client, scope=scope, **params)
        assert answer.status_code == 503, answer.text
        assert answer.json()["code"] == "image_pipeline_unavailable"

    def test_an_accepted_request_writes_no_request_level_row(self, client: Any) -> None:
        answer = _upload(client, scope=CORPUS_IMAGE_SCOPE + " " + UPLOAD_SCOPE)
        assert answer.status_code == 202, answer.text
        assert [r.failure_class for r in _stored_rows(client)] == [None]


class TestRefusedFiles:
    def test_a_refused_file_is_audited_beside_the_accepted_one(
        self, client: Any
    ) -> None:
        """Breaks if only accepted files are audited."""
        files = [("a.png", png(), "image/png"), ("b.svg", SVG, "image/svg+xml")]
        answer = _upload(client, files)
        assert answer.status_code == 202, answer.text
        rows = _stored_rows(client)
        assert sorted((r.status, r.failure_class or "") for r in rows) == [
            ("failed", "image_svg_not_supported"),
            ("success", ""),
        ]
        refused = next(r for r in rows if r.status == "failed")
        assert json.loads(refused.input_media)["bytes"] == len(SVG)


VERDICTS = [
    pytest.param({"scan_id": "i1", "kind": "rejected"}, "rejected_malware", "image_malware_rejected", id="malware"),
    pytest.param({"scan_id": "i1", "kind": "failed"}, "scan_failed", "image_scan_failed", id="scan_failed"),
    pytest.param({"scan_id": "i1", "kind": "clean"}, "scan_failed", "image_scan_failed", id="clean_without_block"),
    pytest.param(_clean_payload(sha256_clean="f" * 64), "scan_failed", "image_rendition_mismatch", id="hash_mismatch"),
    pytest.param(_clean_payload(), "stored", None, id="stored"),
]  # fmt: skip


class TestVerdictRows:
    @pytest.mark.parametrize(("payload", "state", "failure"), VERDICTS)
    async def test_the_row_of_a_verdict_names_its_outcome(
        self,
        staged: tuple[DictProvider, StagedObjects],  # noqa: F811
        payload: dict[str, Any],
        state: str,
        failure: str | None,
    ) -> None:
        """Breaks if a malware hit, a failed scan or a mismatch is recorded as success."""
        await _seed("i1")
        applier = ImageVerdictApplier(
            session_factory=_sessions(),
            staged=staged[1],
            store_factory=MemoryImageStoreFactory(),
            max_bytes=1000,
        )
        assert await applier.apply(payload) is True
        (row,) = await _rows()
        assert ((await _row("i1")).state, row.failure_class) == (state, failure)
        assert row.status == ("failed" if failure else "success")

    async def test_the_writer_refuses_a_class_outside_the_closed_set(
        self, app: Any
    ) -> None:
        """Breaks if the failure class becomes free text."""
        with pytest.raises(ValueError, match="failure class"):
            await audit_row.write_row(USER, question="q", failure_code="made_up")


class TestJanitorRows:
    async def test_an_abandoned_image_gets_one_failed_row(
        self,
        staged: tuple[DictProvider, StagedObjects],  # noqa: F811
    ) -> None:
        """Breaks if the janitor fails a row without saying so."""
        await _seed("i1", created=1_000)
        janitor = StagingJanitor(
            session_factory=_sessions(),
            staged=staged[1],
            grace_seconds=1,
            interval_seconds=0,
        )
        await janitor.sweep_once(now_ms=1_000_000)
        await janitor.sweep_once(now_ms=1_000_000)
        (row,) = await _rows()
        assert (row.status, row.failure_class, row.user_id) == (
            "failed",
            "image_pipeline_unavailable",
            USER,
        )

    async def test_without_the_row_the_scan_stays_open_for_the_next_sweep(
        self,
        staged: tuple[DictProvider, StagedObjects],  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Breaks if the row is settled although its audit row was not stored."""
        real = audit_row.write_row

        async def refuse(*args: Any, **kwargs: Any) -> bool:
            return False

        await _seed("i1", created=1_000)
        janitor = StagingJanitor(
            session_factory=_sessions(),
            staged=staged[1],
            grace_seconds=1,
            interval_seconds=0,
        )
        monkeypatch.setattr(audit_row, "write_row", refuse)
        await janitor.sweep_once(now_ms=1_000_000)
        assert (await _row("i1")).state == "pending_scan"
        monkeypatch.setattr(audit_row, "write_row", real)
        await janitor.sweep_once(now_ms=1_000_000)
        assert ((await _row("i1")).state, len(await _rows())) == ("failed", 1)

    async def test_an_already_settled_image_gets_no_janitor_row(
        self,
        staged: tuple[DictProvider, StagedObjects],  # noqa: F811
    ) -> None:
        await _seed("i1", state="failed", created=1_000)
        janitor = StagingJanitor(
            session_factory=_sessions(),
            staged=staged[1],
            grace_seconds=1,
            interval_seconds=0,
        )
        await janitor.sweep_once(now_ms=1_000_000)
        assert await _rows() == []


class TestReadAudit:
    def test_reading_an_image_row_leaves_a_memory_audit_event(
        self, client: Any
    ) -> None:
        """Breaks if the read is not scheduled for audit."""
        image_id = _upload(client).json()["items"][0]["image_id"]
        with identity(USER, ""):
            assert (
                client.get(f"{PATH}/{image_id}", headers=bearer(USER)).status_code
                == 200
            )
        with identity(OTHER, ""):
            assert (
                client.get(f"{PATH}/{image_id}", headers=bearer(OTHER)).status_code
                == 404
            )
        (event,) = _stored_rows(client, "memory_access")
        detail = json.loads(event.error_detail)
        assert (event.user_id, event.status) == (USER, "success")
        assert (detail["op"], detail["key"], detail["tier"]) == (
            "read",
            image_id,
            "private",
        )


class TestCountAndStateFilters:
    async def test_two_owners_have_separate_private_caps(self, app: Any) -> None:
        """Breaks if the private count drops its owner filter."""
        await _seed("i1")
        await _seed("i2")
        async with _sessions()() as session:
            mine = await limits.count_live(session, "private", USER)
            theirs = await limits.count_live(session, "private", OTHER)
        assert (mine, theirs) == (2, 0)

    def test_a_soft_deleted_row_reads_as_absent(self, client: Any) -> None:
        """Breaks if the read drops the deleted_at filter."""
        image_id = _upload(client).json()["items"][0]["image_id"]

        async def delete() -> None:
            async with _sessions()() as session:
                (await session.get_one(limits.ImageItem, image_id)).deleted_at_ms = 1
                await session.commit()

        assert client.portal is not None
        client.portal.call(delete)
        with identity(USER, ""):
            assert (
                client.get(f"{PATH}/{image_id}", headers=bearer(USER)).status_code
                == 404
            )

    async def test_a_verdict_never_moves_a_row_that_left_pending(
        self, app: Any
    ) -> None:
        """Breaks if the update loses its state condition (the janitor race)."""
        from audittrace.services.image_ingest import settle

        await _seed("i1", state="failed")
        async with _sessions()() as session:
            changed = await session.run_sync(
                settle.update_image_row,
                ImageVerdict.refused("i1", "image_decode_failed"),
            )
        assert (changed, (await _row("i1")).state) == (0, "failed")


class TestStageSeconds:
    def test_intake_and_store_are_timed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if a stage is no longer recorded in the duration histogram."""
        with leak_rig_a1(monkeypatch) as rig:
            monkeypatch.setattr(
                metric, "_stage_seconds", rig.meter.create_histogram("stage_seconds")
            )
            image_id = _upload(client).json()["items"][0]["image_id"]
            assert client.portal is not None
            applier = ImageVerdictApplier(
                session_factory=_sessions(),
                staged=StagedObjects(DictProvider(), "shared"),
                store_factory=MemoryImageStoreFactory(),
                max_bytes=1000,
            )
            client.portal.call(applier.apply, {"scan_id": image_id, "kind": "rejected"})
            stages = sorted(labels["stage"] for _, labels in rig.points())
        assert stages == ["intake", "store"]
