"""IR-1 review r1: row-level security of ``image_items`` on a REAL Postgres.

The shared throwaway ``postgres:18.3``; the migrations run through alembic by a
NOSUPERUSER NOBYPASSRLS role that OWNS the tables, so only FORCE keeps the owner
behind the policies. Falsifiable: FORCE removed, the read policy opened, or the
insert policy opened each turns a test red. The catalogue is asked, never the
migration text.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

ALICE, BOB = "a" * 36, "b" * 36
INSERT = text(
    "INSERT INTO image_items (id, owner_user_id, tier, state, sources_outcome, "
    "sha256_original, bytes_original, created_at_ms, modified_at_ms) VALUES "
    "(:id, :owner, :tier, 'stored', 'missing', repeat('a', 64), 1, 1, 1)"
)


class Lane:
    """One database, migrated to head by its non-superuser owner."""

    def __init__(self, admin_url: str, stack: contextlib.ExitStack) -> None:
        tag = uuid.uuid4().hex[:10]
        database, owner = f"m044_{tag}", f"owner_{tag}"
        secret = uuid.uuid4().hex  # throwaway role password, never leaves the process
        server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        stack.callback(server.dispose)
        with server.connect() as conn:
            conn.execute(
                text(
                    f'CREATE ROLE "{owner}" LOGIN NOSUPERUSER NOBYPASSRLS '
                    f"PASSWORD '{secret}'"
                )
            )
            conn.execute(text(f'CREATE DATABASE "{database}" OWNER "{owner}"'))
        url = make_url(admin_url).set(
            database=database, username=owner, password=secret
        )
        self.engine: Engine = create_engine(url)
        stack.callback(self.engine.dispose)
        config = Config("alembic.ini")
        with self.engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, "head")

    def run(self, user: str, sql: Any, **params: Any) -> Any:
        """One transaction bound to ``user``; the rows, or the row count."""
        with self.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.current_user_id', :u, true)"), {"u": user}
            )
            result = conn.execute(text(sql) if isinstance(sql, str) else sql, params)
            return result.fetchall() if result.returns_rows else result.rowcount

    def add(self, owner: str, *, tier: str = "private", bound: str = "") -> str:
        image_id = str(uuid.uuid4())
        self.run(bound or owner, INSERT, id=image_id, owner=owner, tier=tier)
        return image_id


@pytest.fixture
def lane(shared_postgres_url: str) -> Iterator[Lane]:
    with contextlib.ExitStack() as stack:
        yield Lane(shared_postgres_url, stack)


class TestImageItemRowSecurity:
    def test_the_catalogue_says_enabled_and_forced(self, lane: Lane) -> None:
        """Breaks if FORCE (or ENABLE) is removed from the revision."""
        flags = lane.run(
            ALICE,
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE oid = 'image_items'::regclass",
        )
        assert [tuple(row) for row in flags] == [(True, True)]

    def test_control_the_owner_role_has_no_bypass(self, lane: Lane) -> None:
        role = lane.run(
            ALICE,
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user",
        )
        assert [tuple(row) for row in role] == [(False, False)]

    def test_another_user_reads_no_private_row_and_every_corpus_row(
        self, lane: Lane
    ) -> None:
        """Breaks if the read policy is opened, or FORCE removed."""
        private = lane.add(ALICE)
        shared = lane.add(ALICE, tier="corpus")
        seen = {row[0] for row in lane.run(BOB, "SELECT id FROM image_items")}
        assert seen == {shared}
        mine = {row[0] for row in lane.run(ALICE, "SELECT id FROM image_items")}
        assert mine == {private, shared}

    def test_an_unbound_session_reads_only_corpus_rows(self, lane: Lane) -> None:
        lane.add(ALICE)
        shared = lane.add(ALICE, tier="corpus")
        assert [r[0] for r in lane.run("", "SELECT id FROM image_items")] == [shared]

    def test_nobody_inserts_a_row_for_another_owner(self, lane: Lane) -> None:
        """Breaks if the insert policy is opened, or FORCE removed."""
        with pytest.raises(ProgrammingError, match="row-level security"):
            lane.add(ALICE, bound=BOB)

    def test_nobody_updates_gives_away_or_deletes_another_users_row(
        self, lane: Lane
    ) -> None:
        """Breaks if the update policy is opened, or FORCE removed."""
        shared = lane.add(ALICE, tier="corpus")
        assert lane.run(BOB, "UPDATE image_items SET state = 'failed'") == 0
        assert lane.run(BOB, "DELETE FROM image_items") == 0
        with pytest.raises(ProgrammingError, match="row-level security"):
            lane.run(
                ALICE,
                "UPDATE image_items SET owner_user_id = :o WHERE id = :id",
                o=BOB,
                id=shared,
            )
