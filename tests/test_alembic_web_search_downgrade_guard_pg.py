"""B6 WEB-SEARCH-AUDITED S1 r2 F3 -- the 043 downgrade guard on REAL Postgres.

Mirrors ``tests/test_alembic_output_media_downgrade_guard_pg.py`` for ``web_search``: the
shared throwaway ``postgres:18.3`` (``shared_postgres_url``), migrations run through alembic
by a NOSUPERUSER NOBYPASSRLS role that OWNS the tables, as a deployment's migration role does.

(a) the count is right UNDER FORCE with another user's rows (a plain count by the owner sees
    none of them: ``interactions`` has FORCED row-level security);
(b) FORCE is on again after a REFUSED downgrade and after a SUCCESSFUL one, the column is
    still there after a refusal, and the head did not move;
(c) a role that does not own the table fails closed: it raises, nothing changes.

Falsifiability (the neuters are recorded in the build record): 043 no longer restores FORCE
after a successful downgrade -> ``test_after_a_successful_downgrade_force_is_on_again`` RED;
043 no longer lifts FORCE for the count -> the count raises and the refusal tests go RED.
``TestNeuterMechanism`` runs the guard's own count both ways on this server.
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

MEDIA = '{"results":[],"pages":[]}'
SEARCH_ROWS = "SELECT count(*) FROM interactions WHERE web_search IS NOT NULL"
FORCED = "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'interactions'::regclass"
HAS_COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'interactions' AND column_name = 'web_search'"
)
INSERT = text(
    "INSERT INTO interactions (project, source, question, answer, prompt_tokens, "
    "completion_tokens, timestamp, status, user_id, web_search) VALUES "
    "('p', 's', 'q', 'a', 0, 0, '2026-12-01T00:00:00', 'success', :user_id, :media)"
)
#: One step: 043 -> 042 (the guard under test is 043's own downgrade).
BELOW_043 = "540bf1e591bf"


class Lane:
    """One database, migrated to head by a non-superuser owner; a second, non-owner role."""

    def __init__(self, admin_url: str, stack: contextlib.ExitStack) -> None:
        tag = uuid.uuid4().hex[:10]
        self.db, self.owner, self.other = f"m043_{tag}", f"owner_{tag}", f"other_{tag}"
        secret = uuid.uuid4().hex  # throwaway role password, never leaves this process
        server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        stack.callback(server.dispose)
        with server.connect() as conn:
            for role in (self.owner, self.other):
                conn.execute(
                    text(
                        f'CREATE ROLE "{role}" LOGIN NOSUPERUSER NOBYPASSRLS '
                        f"PASSWORD '{secret}'"
                    )
                )
            conn.execute(text(f'CREATE DATABASE "{self.db}" OWNER "{self.owner}"'))
        base = make_url(admin_url).set(database=self.db)
        self.admin = create_engine(base, isolation_level="AUTOCOMMIT")
        self.as_owner = create_engine(base.set(username=self.owner, password=secret))
        self.as_other = create_engine(base.set(username=self.other, password=secret))
        for engine in (self.admin, self.as_owner, self.as_other):
            stack.callback(engine.dispose)
        self.migrate(self.as_owner, "upgrade", "head")
        self.head = self.scalar("SELECT version_num FROM alembic_version")
        with self.admin.connect() as conn:
            conn.execute(
                text(f'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{self.other}"')
            )

    def migrate(self, engine: Engine, direction: str, step: str) -> None:
        cfg = Config("alembic.ini")
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            getattr(command, direction)(cfg, step)

    def scalar(self, sql: str, engine: Engine | None = None) -> Any:
        with (engine or self.admin).connect() as conn:
            return conn.execute(text(sql)).scalar_one()

    def write_rows(self, search_rows: int, plain_rows: int = 1) -> None:
        """Rows of ANOTHER user, written the way the service does (identity bound)."""
        with self.as_owner.begin() as conn:
            conn.execute(text("SELECT set_config('app.current_user_id', 'u1', true)"))
            for index in range(search_rows + plain_rows):
                media = MEDIA if index < search_rows else None
                conn.execute(INSERT, {"user_id": "u1", "media": media})

    def state(self) -> dict[str, Any]:
        return {
            "column": self.scalar(HAS_COLUMN) == 1,
            "forced": self.scalar(FORCED),
            "at_head": self.scalar("SELECT version_num FROM alembic_version")
            == self.head,
            "rows": self.scalar("SELECT count(*) FROM interactions"),
        }


@pytest.fixture
def lane(shared_postgres_url: str) -> Iterator[Lane]:
    with contextlib.ExitStack() as stack:
        yield Lane(shared_postgres_url, stack)


class TestCountUnderForcedRowSecurity:
    def test_control_the_migration_role_is_an_owner_without_bypass(
        self, lane: Lane
    ) -> None:
        role = (
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        owns = (
            "SELECT pg_get_userbyid(relowner) = current_user FROM pg_class "
            "WHERE oid = 'interactions'::regclass"
        )
        assert lane.scalar(role, lane.as_owner) is False
        assert lane.scalar(owns, lane.as_owner) is True
        assert lane.scalar(FORCED) is True
        assert lane.scalar("SHOW server_version").startswith("18.")

    def test_a_plain_count_is_blind_and_the_guard_is_not(self, lane: Lane) -> None:
        lane.write_rows(search_rows=2)
        assert lane.scalar(SEARCH_ROWS) == 2, "control: the rows exist"
        assert lane.scalar(SEARCH_ROWS, lane.as_owner) == 0, "why a plain count fails"
        with pytest.raises(RuntimeError, match="2 rows record a search"):
            lane.migrate(lane.as_owner, "downgrade", BELOW_043)


class TestForceIsRestored:
    def test_after_a_refused_downgrade_nothing_changed(self, lane: Lane) -> None:
        lane.write_rows(search_rows=2)
        with pytest.raises(RuntimeError, match="refusing to drop"):
            lane.migrate(lane.as_owner, "downgrade", BELOW_043)
        assert lane.state() == {
            "column": True,
            "forced": True,
            "at_head": True,
            "rows": 3,
        }
        assert lane.scalar(SEARCH_ROWS) == 2
        assert lane.scalar(SEARCH_ROWS, lane.as_owner) == 0, "the policy filters again"

    def test_after_a_successful_downgrade_force_is_on_again(self, lane: Lane) -> None:
        lane.write_rows(search_rows=0)
        lane.migrate(lane.as_owner, "downgrade", BELOW_043)
        assert lane.state() == {
            "column": False,
            "forced": True,
            "at_head": False,
            "rows": 1,
        }
        assert lane.scalar("SELECT count(*) FROM interactions", lane.as_owner) == 0


class TestNonOwnerFailsClosed:
    @pytest.mark.parametrize("search_rows", [0, 2])
    def test_a_role_that_does_not_own_the_table_changes_nothing(
        self, lane: Lane, search_rows: int
    ) -> None:
        lane.write_rows(search_rows=search_rows)
        before = lane.state()
        with pytest.raises(ProgrammingError, match="must be owner of table"):
            lane.migrate(lane.as_other, "downgrade", BELOW_043)
        assert lane.state() == before
        assert before["column"] is True and before["forced"] is True
        assert lane.scalar(SEARCH_ROWS) == search_rows


class TestNeuterMechanism:
    """What the guard's count does on THIS server with FORCE left on (the premise of the
    spec's predicted neuter and of gate r3 O3's correction)."""

    def test_with_force_on_row_security_off_makes_the_owners_count_raise(
        self, lane: Lane
    ) -> None:
        lane.write_rows(search_rows=1)
        with pytest.raises(ProgrammingError, match="row-level security"):
            with lane.as_owner.begin() as conn:
                conn.execute(text("SET LOCAL row_security = off"))
                conn.execute(text(SEARCH_ROWS))

    def test_with_force_lifted_the_same_count_sees_every_row(self, lane: Lane) -> None:
        lane.write_rows(search_rows=1)
        with lane.as_owner.begin() as conn:
            conn.execute(text("ALTER TABLE interactions NO FORCE ROW LEVEL SECURITY"))
            conn.execute(text("SET LOCAL row_security = off"))
            assert conn.execute(text(SEARCH_ROWS)).scalar_one() == 1
            conn.execute(text("ALTER TABLE interactions FORCE ROW LEVEL SECURITY"))

    def test_with_both_dropped_the_owners_count_is_zero(self, lane: Lane) -> None:
        """The mechanism that makes the guard pass and the drop happen: no FORCE lift
        AND no ``row_security = off`` (what the 040 test's neuter edits remove)."""
        lane.write_rows(search_rows=1)
        assert lane.scalar(SEARCH_ROWS, lane.as_owner) == 0
