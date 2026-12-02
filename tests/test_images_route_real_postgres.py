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


class TestTheFailedRowStoresNoCallerText:
    """A last-resort row that stores caller text can be refused for the same reason as the
    success row and leave a call with no row. The failed row takes none."""

    async def test_a_success_row_refused_for_its_project_still_leaves_a_failed_row(
        self, pg: _Db, tolerant: Any, served: FakeUpstream
    ) -> None:
        # An unforeseen refusal that depends on caller text (a value inside the bound).
        async with pg.factory() as db:
            await db.execute(
                text(
                    "ALTER TABLE interactions ADD CONSTRAINT no_poison "
                    "CHECK (project <> 'poison' AND question NOT LIKE '%poison%')"
                )
            )
            await db.commit()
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

    async def test_the_failed_row_writer_is_given_no_caller_controlled_string(
        self,
        pg: _Db,
        tolerant: Any,
        served: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        real = images_route._persist_interaction

        async def spy(*args: Any, **kwargs: Any) -> Any:
            calls.append((args, kwargs))
            return await real(*args, **kwargs)

        monkeypatch.setattr(images_route, "_persist_interaction", spy)
        # Hostile caller text in every field a row could store; the call is refused (a
        # NUL), so only the failed row is written.
        response = post_images(
            tolerant,
            {
                **good_request(prompt=f"HOSTILE-PROMPT{NUL}"),
                "model": "HOSTILE-MODEL",
                "project": "HOSTILE-PROJECT",
                "metadata": {"project": "HOSTILE-META"},
            },
            headers={"X-Project": "HOSTILE-HEADER"},
        )
        assert response.status_code == 400
        assert len(calls) == 1
        args, kwargs = calls[0]
        project, _source, question, answer = args[0], args[1], args[2], args[3]
        assert (project, question, answer) == ("default", "", "")
        stored_text = " ".join(
            str(v) for v in [*args, *kwargs.values()] if isinstance(v, str)
        )
        for marker in ("HOSTILE-PROMPT", "HOSTILE-PROJECT", "HOSTILE-META"):
            assert marker not in stored_text
        assert "HOSTILE-HEADER" not in stored_text

    def test_the_failed_row_writer_has_no_parameter_that_could_carry_caller_text(
        self,
    ) -> None:
        names = set(inspect.signature(images_route._write_failed_row).parameters)
        assert not names & {"payload", "question", "project", "answer", "prompt"}
