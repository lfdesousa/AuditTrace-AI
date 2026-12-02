"""IMAGES-AUDITED round 4 -- the row write of the image route, on REAL Postgres.

Rule: an image is never relayed unless its success row was stored, and text Postgres
cannot store (a NUL) never reaches the row writer. SQLite accepts a NUL and a persist that
"returns None" is invisible to it, so these shapes are proven on the suite's real server.

Shapes: a NUL in the prompt, the model, ``metadata.project``; a NUL in the upstream
``revised_prompt`` and in an upstream error body; a success-row write that the database
refuses (a real CHECK constraint, not a monkeypatched raise); a database that refuses every
write (the table is absent).

Round 5 adds the project-tag bound (``interactions.project`` carries a btree index that
cannot hold a long value) and the caller-text-free failed row; see ``TestProjectBound``
and ``TestTheFailedRowStoresNoCallerText``. Neuters: drop the bound ->
``TestProjectBound``; give the failed row caller text again ->
``TestTheFailedRowStoresNoCallerText``.

Neuters (each alone, recorded in the build record): drop the ``None`` check of the row
writer -> ``TestAnUnstoredSuccessRowIsNeverRelayed``; drop the NUL classification of the
caller body -> ``TestNulCallerText``; drop it from the upstream digest / error body ->
``TestNulUpstreamText``.
"""

from __future__ import annotations

import base64
import inspect
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from audittrace.db.models import Base, InteractionRecord
from audittrace.routes import images as images_route
from audittrace.services.images import request as images_request
from tests._images_rig import (
    JPEG,
    FakeUpstream,
    good_request,
    image_body,
    images_env,
    ok,
    post_images,
)
from tests.test_acl_ownership_rls import _wired_postgres_factory

B64 = base64.b64encode(JPEG).decode()
NUL = "\u0000"


class _Db:
    """One throwaway schema of the shared server holding the ``interactions`` table."""

    def __init__(self, factory: Any) -> None:
        self.factory = factory

    async def rows(self) -> list[InteractionRecord]:
        async with self.factory() as db:
            return list((await db.execute(select(InteractionRecord))).scalars().all())


async def _db_in_new_schema(url: str, *, with_table: bool) -> AsyncIterator[_Db]:
    schema = "img_r4_" + uuid.uuid4().hex[:10]
    admin = create_async_engine(url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(
        url,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        if with_table:
            async with engine.begin() as conn:
                await conn.run_sync(
                    lambda sync: Base.metadata.create_all(
                        sync, tables=[InteractionRecord.__table__]
                    )
                )
        yield _Db(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


def _async_url(shared_postgres_url: str) -> Any:
    return make_url(shared_postgres_url).set(drivername="postgresql+asyncpg")


@pytest.fixture
async def pg(shared_postgres_url: str) -> AsyncIterator[_Db]:
    async for db in _db_in_new_schema(_async_url(shared_postgres_url), with_table=True):
        yield db


@pytest.fixture
async def pg_without_table(shared_postgres_url: str) -> AsyncIterator[_Db]:
    async for db in _db_in_new_schema(
        _async_url(shared_postgres_url), with_table=False
    ):
        yield db


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Any:
    with FakeUpstream() as fake:
        with images_env(
            monkeypatch, images_url=fake.base_url, images_api_key="provider-key"
        ):
            yield fake


def _client_on(app: Any, db: _Db) -> Iterator[Any]:
    """A client that turns an escaped exception into a 500, writing to ``db``. The factory
    is wired AFTER the lifespan has started (it resets the container)."""
    from fastapi.testclient import TestClient

    with TestClient(app, raise_server_exceptions=False) as c:
        with _wired_postgres_factory(db.factory):
            yield c


@pytest.fixture
def tolerant(app: Any, pg: _Db) -> Iterator[Any]:
    yield from _client_on(app, pg)


@pytest.fixture
def tolerant_down(app: Any, pg_without_table: _Db) -> Iterator[Any]:
    yield from _client_on(app, pg_without_table)


class TestControl:
    async def test_a_plain_call_stores_one_success_row_and_relays(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        response = post_images(tolerant, good_request())
        rows = await pg.rows()
        assert response.status_code == 200
        assert [r.status for r in rows] == ["success"]


class TestNulCallerText:
    @pytest.mark.parametrize(
        "body",
        [
            {**good_request(), "prompt": f"a{NUL}b"},
            {**good_request(), "model": f"flux{NUL}"},
            {**good_request(), "metadata": {"project": f"a{NUL}b"}},
            {**good_request(), "x": f"a{NUL}b"},
        ],
        ids=["prompt", "model", "metadata_project", "unknown_field"],
    )
    async def test_a_nul_is_a_400_with_one_failed_row_and_no_upstream_call(
        self, body: dict[str, Any], pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        response = post_images(tolerant, body)
        rows = await pg.rows()
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "images_bad_request"
        assert [(r.status, r.failure_class) for r in rows] == [
            ("failed", "images_bad_request")
        ]
        assert served.requests == []
        assert B64 not in response.text

    async def test_a_backslash_u0000_text_is_not_a_nul(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        response = post_images(tolerant, good_request(prompt="the text \\u0000 itself"))
        assert response.status_code == 200
        assert [r.status for r in await pg.rows()] == ["success"]

    def test_encodable_refuses_a_nul_in_a_value_a_key_and_a_nested_value(self) -> None:
        assert not images_request.encodable({"a": f"x{NUL}"})
        assert not images_request.encodable({f"k{NUL}": 1})
        assert not images_request.encodable({"a": [{"b": f"{NUL}"}]})
        assert images_request.encodable({"a": "x\\u0000", "b": "\\\\u0000"})


class TestNulUpstreamText:
    async def test_a_nul_in_revised_prompt_is_a_502_and_the_image_is_not_relayed(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(image_body(JPEG, revised=f"a{NUL}b"))
        response = post_images(tolerant, good_request())
        rows = await pg.rows()
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "images_bad_upstream_body"
        assert B64 not in response.text
        assert [(r.status, r.failure_class) for r in rows] == [
            ("failed", "images_bad_upstream_body")
        ]

    async def test_a_nul_in_an_upstream_error_body_is_one_failed_row(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: (
            400,
            {"content-type": "text/plain"},
            f"bad {NUL} echo".encode(),
        )
        response = post_images(tolerant, good_request())
        rows = await pg.rows()
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "images_bad_upstream_body"
        assert [(r.status, r.failure_class) for r in rows] == [
            ("failed", "images_bad_upstream_body")
        ]
        assert NUL not in (rows[0].error_detail or "")
        assert "status=400" in (rows[0].error_detail or "")


class TestAnUnstoredSuccessRowIsNeverRelayed:
    async def test_a_success_row_the_database_refuses_is_not_relayed(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        # A REAL constraint, not a monkeypatched raise: the server itself refuses the
        # success row; the failed row is accepted.
        async with pg.factory() as db:
            await db.execute(
                text(
                    "ALTER TABLE interactions "
                    "ADD CONSTRAINT only_failed CHECK (status <> 'success')"
                )
            )
            await db.commit()
        response = post_images(tolerant, good_request())
        rows = await pg.rows()
        assert B64 not in response.text
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "images_upstream_error"
        assert [(r.status, r.failure_class) for r in rows] == [
            ("failed", "images_upstream_error")
        ]

    async def test_a_database_that_refuses_every_write_relays_nothing_and_logs_it(
        self,
        tolerant_down: Any,
        served: FakeUpstream,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="audittrace.routes.images"):
            response = post_images(tolerant_down, good_request())
        assert B64 not in response.text
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "images_upstream_error"
        assert served.requests, "the upstream was reached; only the row store is down"
        # The attempt is logged with the call's identifiers, never with caller text.
        messages = [
            r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR
        ]
        assert any("image audit row not stored" in m for m in messages)
        assert not any("a lighthouse" in m for m in messages)


class TestProjectBound:
    """B5-r4: a project tag the btree index of ``interactions.project`` cannot hold (any of
    the three sources) left a call with ZERO rows on a healthy database. It is now a 400
    ``images_bad_request`` with one failed row, and the upstream is never called."""

    @pytest.mark.parametrize(
        ("headers", "body"),
        [
            ({"X-Project": "p" * 8000}, good_request()),
            ({}, {**good_request(), "metadata": {"project": "m" * 20000}}),
            ({}, {**good_request(), "project": "b" * 20000}),
            ({}, {**good_request(), "metadata": {"project": "m" * 256}}),
            ({"X-Project": "short"}, {**good_request(), "project": "b" * 20000}),
        ],
        ids=[
            "header_8k",
            "metadata_20k",
            "body_20k",
            "metadata_just_over",
            "header_wins_but_body_over",
        ],
    )
    async def test_an_over_long_project_is_a_400_with_one_row_and_no_upstream_call(
        self,
        headers: dict[str, str],
        body: dict[str, Any],
        pg: _Db,
        tolerant: Any,
        served: FakeUpstream,
    ) -> None:
        response = post_images(tolerant, body, headers=headers)
        rows = await pg.rows()
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "images_bad_request"
        assert response.json()["error"]["param"] == "project"
        assert [(r.status, r.failure_class, r.project) for r in rows] == [
            ("failed", "images_bad_request", "default")
        ]
        assert served.requests == []
        assert B64 not in response.text

    @pytest.mark.parametrize("where", ["metadata", "body"])
    async def test_a_project_at_the_limit_is_stored_whole(
        self, where: str, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        project = "é" * images_request.PROJECT_MAX_CHARS
        body = (
            {**good_request(), "metadata": {"project": project}}
            if where == "metadata"
            else {**good_request(), "project": project}
        )
        response = post_images(tolerant, body)
        rows = await pg.rows()
        assert response.status_code == 200
        assert [(r.status, r.project) for r in rows] == [("success", project)]

    async def test_a_wide_unicode_project_at_the_limit_fits_the_index(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        # 255 four-byte characters = 1020 bytes, below the btree limit of about 2700.
        project = "\U0001f600" * images_request.PROJECT_MAX_CHARS
        response = post_images(tolerant, {**good_request(), "project": project})
        assert response.status_code == 200
        assert [(r.status, r.project) for r in await pg.rows()] == [
            ("success", project)
        ]


async def _add_check(db: _Db, name: str, condition: str) -> None:
    async with db.factory() as session:
        await session.execute(
            text(f"ALTER TABLE interactions ADD CONSTRAINT {name} CHECK ({condition})")
        )
        await session.commit()


class TestTheFailedRowKeepsTheBoundedCallerText:
    """B6-r5: a refusal row (an upstream 400/401/500) records what was asked and for which
    project, as spec 4.3 says; the caller-text-free form is the FALLBACK only."""

    @pytest.mark.parametrize(
        ("status", "failure_class"),
        [
            (400, "images_upstream_rejected"),
            (401, "images_upstream_auth"),
            (500, "images_upstream_error"),
        ],
    )
    async def test_an_upstream_refusal_keeps_the_project_and_the_prompt(
        self,
        status: int,
        failure_class: str,
        pg: _Db,
        tolerant: Any,
        served: FakeUpstream,
    ) -> None:
        served.respond = lambda _i: (
            status,
            {"content-type": "application/json"},
            json.dumps({"error": {"message": "refused", "code": "x"}}).encode(),
        )
        response = post_images(
            tolerant,
            good_request(prompt="a red tractor in a field, marker-dev1"),
            headers={"X-Project": "team-a"},
        )
        rows = await pg.rows()
        assert response.status_code in (400, 502)
        assert [(r.status, r.failure_class, r.project, r.question) for r in rows] == [
            (
                "failed",
                failure_class,
                "team-a",
                "a red tractor in a field, marker-dev1",
            )
        ]


class TestTheFallbackRowStoresNoCallerText:
    """When the first failed-row write is refused, ONE fallback row is written that holds
    no caller text: project ``default``, empty question and answer, empty model, a computed
    session id, ``unknown`` source, no console message id, a fixed detail."""

    async def test_a_success_row_refused_for_its_model_still_leaves_one_failed_row(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        # n22: a refusal keyed on the caller's model; both the success row and the first
        # failed row carry it, so only the fallback can be stored.
        await _add_check(pg, "no_poison_model", "model NOT LIKE 'POISON%'")
        response = post_images(tolerant, good_request(model="POISON-model"))
        rows = await pg.rows()
        assert B64 not in response.text
        assert response.status_code == 502
        assert [(r.status, r.failure_class, r.model) for r in rows] == [
            ("failed", "images_upstream_error", "")
        ]

    async def test_a_success_row_refused_for_its_project_still_leaves_a_failed_row(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        await _add_check(
            pg,
            "no_poison",
            "project <> 'poison' AND question NOT LIKE '%poison%'",
        )
        response = post_images(
            tolerant,
            {**good_request(prompt="a poison prompt"), "project": "poison"},
            headers={"X-Project": "poison"},
        )
        rows = await pg.rows()
        assert B64 not in response.text
        assert response.status_code == 502
        assert [(r.status, r.failure_class, r.project, r.question) for r in rows] == [
            ("failed", "images_upstream_error", "default", "")
        ]

    async def test_the_fallback_row_carries_no_caller_identifier(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        await _add_check(pg, "no_poison_model", "model NOT LIKE 'POISON%'")
        post_images(
            tolerant,
            good_request(model="POISON-model", prompt="a secret prompt"),
            headers={
                "X-Source": "mysource",
                "X-Session-Id": "caller-session-1",
                "X-AuditTrace-Message-Id": "msg-caller-1",
                "X-Project": "team-a",
            },
        )
        (row,) = await pg.rows()
        assert row.project == "default"
        assert row.source == "unknown"
        assert row.question == "" and row.answer == ""
        assert row.model == ""
        assert row.client_message_id is None
        assert row.session_id not in (None, "", "caller-session-1")
        assert row.session_id.startswith("unknown-")
        assert "POISON" not in (row.error_detail or "")
        assert "secret" not in (row.error_detail or "")

    async def test_the_first_attempt_keeps_the_caller_identifiers(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: (500, {"content-type": "text/plain"}, b"boom")
        post_images(
            tolerant,
            good_request(),
            headers={
                "X-Source": "mysource",
                "X-Session-Id": "caller-session-1",
                "X-AuditTrace-Message-Id": "msg-caller-1",
            },
        )
        (row,) = await pg.rows()
        assert (row.source, row.session_id, row.client_message_id, row.model) == (
            "mysource",
            "caller-session-1",
            "msg-caller-1",
            "flux",
        )

    async def test_the_fallback_writer_is_given_no_caller_controlled_string(
        self,
        pg: _Db,
        tolerant: Any,
        served: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Hostile text WITHOUT a NUL in every field a row could store; the database
        # refuses the first failed row for the model, so the fallback is written.
        await _add_check(pg, "no_hostile_model", "model NOT LIKE 'HOSTILE%'")
        calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        real = images_route._persist_interaction

        async def spy(*args: Any, **kwargs: Any) -> Any:
            calls.append((args, kwargs))
            return await real(*args, **kwargs)

        monkeypatch.setattr(images_route, "_persist_interaction", spy)
        served.respond = lambda _i: (500, {"content-type": "text/plain"}, b"boom")
        post_images(
            tolerant,
            {
                **good_request(prompt="HOSTILE-PROMPT"),
                "model": "HOSTILE-MODEL",
                "project": "HOSTILE-PROJECT",
                "metadata": {"project": "HOSTILE-META"},
            },
            headers={
                "X-Project": "HOSTILE-HEADER",
                "X-Source": "hostile-source",
                "X-Session-Id": "HOSTILE-SESSION",
                "X-AuditTrace-Message-Id": "HOSTILE-MSG",
            },
        )
        assert len(calls) == 2, "first attempt refused, then exactly one fallback"
        first_args, _ = calls[0]
        assert first_args[0] == "HOSTILE-HEADER" and first_args[2] == "HOSTILE-PROMPT"
        args, kwargs = calls[1]
        assert (args[0], args[2], args[3], args[7]) == ("default", "", "", "")
        stored_text = " ".join(
            str(v) for v in [*args, *kwargs.values()] if isinstance(v, str)
        )
        for marker in (
            "HOSTILE-PROMPT",
            "HOSTILE-MODEL",
            "HOSTILE-PROJECT",
            "HOSTILE-META",
            "HOSTILE-HEADER",
            "HOSTILE-SESSION",
            "hostile-source",
        ):
            assert marker not in stored_text
        assert kwargs.get("client_message_id") is None
        (row,) = await pg.rows()
        assert row.client_message_id is None

    @pytest.mark.parametrize(
        ("body", "headers"),
        [
            ({**good_request(), "prompt": f"a{NUL}b"}, {}),
            (good_request(), {"X-Project": "p" * 300}),
            (good_request(prompt="p" * 100000), {"X-Project": "team-a"}),
        ],
        ids=["nul_body", "over_long_project", "over_long_prompt"],
    )
    async def test_when_caller_text_is_the_refusal_reason_the_first_write_is_the_fallback(
        self,
        body: dict[str, Any],
        headers: dict[str, str],
        pg: _Db,
        tolerant: Any,
        served: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[tuple[Any, ...]] = []
        real = images_route._persist_interaction

        async def spy(*args: Any, **kwargs: Any) -> Any:
            calls.append(args)
            return await real(*args, **kwargs)

        monkeypatch.setattr(images_route, "_persist_interaction", spy)
        response = post_images(tolerant, body, headers=headers)
        assert response.status_code == 400
        assert len(calls) == 1
        assert (calls[0][0], calls[0][2], calls[0][3], calls[0][7]) == (
            "default",
            "",
            "",
            "",
        )
        (row,) = await pg.rows()
        assert (row.status, row.project, row.question, row.model) == (
            "failed",
            "default",
            "",
            "",
        )

    def test_the_fallback_row_writer_takes_no_caller_controlled_parameter(
        self,
    ) -> None:
        names = set(inspect.signature(images_route._write_fallback_row).parameters)
        assert not names & {
            "payload",
            "question",
            "project",
            "answer",
            "prompt",
            "model",
        }


def _echoing_400(marker: str) -> Any:
    """An upstream refusal that echoes the caller's prompt back, as providers do."""
    body = json.dumps(
        {"error": {"message": f"Your prompt '{marker}' violates policy"}}
    ).encode()
    return lambda _i: (400, {"content-type": "application/json"}, body)


class TestTheFallbackDetailIsFixed:
    """B7-r6: after a refused first write the fallback row's detail is the fixed text, never
    the error's own text (an upstream may echo the caller's prompt, and a refusal keyed on
    that text must not leave the call without its row). Neuter: keep ``error.error_detail``
    for the fallback -> both tests fail."""

    async def test_an_upstream_echo_of_the_prompt_never_reaches_the_fallback_row(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        await _add_check(pg, "no_echo_question", "question NOT LIKE '%ECHOME%'")
        served.respond = _echoing_400("ECHOME secret plan")
        response = post_images(
            tolerant,
            good_request(prompt="ECHOME secret plan"),
            headers={"X-Project": "team-a"},
        )
        rows = await pg.rows()
        assert response.status_code == 400
        assert len(rows) == 1
        (row,) = rows
        assert row.status == "failed"
        assert row.failure_class == "images_upstream_rejected"
        assert row.error_detail == images_route._FALLBACK_DETAIL
        assert "ECHOME" not in json.dumps(
            {
                c.name: str(getattr(row, c.name))
                for c in InteractionRecord.__table__.columns
            }
        )

    async def test_a_refusal_keyed_on_the_upstream_text_still_leaves_one_row(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        await _add_check(
            pg,
            "no_upstream_text",
            "error_detail IS NULL OR error_detail NOT LIKE '%boom-marker%'",
        )
        served.respond = lambda _i: (
            500,
            {"content-type": "text/plain"},
            b"boom-marker",
        )
        response = post_images(
            tolerant, good_request(), headers={"X-Project": "team-a"}
        )
        rows = await pg.rows()
        assert response.status_code == 502
        assert len(rows) == 1
        assert rows[0].status == "failed"
        assert rows[0].error_detail != "boom-marker"
        assert "boom-marker" not in (rows[0].error_detail or "")


class TestThePromptCapBoundary:
    """A-r6-1: a prompt exactly at the cap keeps its project and prompt on the failed row;
    one character over goes straight to the caller-text-free fallback. Neuter: move the
    boundary by one (``> cap + 1``) -> the over-cap case fails."""

    async def test_a_prompt_at_the_cap_keeps_the_project_and_the_prompt(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        cap = images_route.get_settings().images_max_prompt_chars
        prompt = "q" * cap
        served.respond = _echoing_400("x")
        post_images(
            tolerant, good_request(prompt=prompt), headers={"X-Project": "team-a"}
        )
        (row,) = await pg.rows()
        assert (row.project, row.question) == ("team-a", prompt)

    async def test_a_prompt_one_over_the_cap_goes_straight_to_the_fallback(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        cap = images_route.get_settings().images_max_prompt_chars
        response = post_images(
            tolerant,
            good_request(prompt="q" * (cap + 1)),
            headers={"X-Project": "team-a"},
        )
        (row,) = await pg.rows()
        assert response.status_code == 400
        assert (row.project, row.question) == ("default", "")
