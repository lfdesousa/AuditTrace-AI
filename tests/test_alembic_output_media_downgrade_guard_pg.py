"""IMAGES-AUDITED AC-C1e (gate r3 O3) -- the 042 downgrade guard on REAL Postgres.

Mirrors ``tests/test_alembic_input_media_downgrade_guard_pg.py`` for ``output_media``: the
shared throwaway ``postgres:18.3`` (``shared_postgres_url``), migrations run through alembic
by a NOSUPERUSER NOBYPASSRLS role that OWNS the tables, as a deployment's migration role does.

(a) the count is right UNDER FORCE with another user's rows (a plain count by the owner sees
    none of them: ``interactions`` has FORCED row-level security);
(b) FORCE is on again after a REFUSED downgrade and after a SUCCESSFUL one, the column is
    still there after a refusal, and the head did not move;
(c) a role that does not own the table fails closed: it raises, nothing changes.

The spec's prediction for the neuter ("drop the FORCE lift -> the guard counts 0 and the
drop happens") was NOT assumed. Gate r3 O3 predicted the opposite mechanism: with FORCE
still on, ``SET LOCAL row_security = off`` makes a policy-filtered count RAISE instead of
answer 0, so dropping the lift alone fails the "none" case. ``TestNeuterMechanism`` runs
the guard's own count both ways on this server and records what it does (the build record
carries the measured outcome of editing the migration: see ``neuters.log``).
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

MEDIA = '{"images":[{"index":0,"mime":"image/jpeg","bytes":4,"sha256":"00"}],"upstream_host":"h"}'
IMAGE_ROWS = "SELECT count(*) FROM interactions WHERE output_media IS NOT NULL"
FORCED = "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'interactions'::regclass"
HAS_COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'interactions' AND column_name = 'output_media'"
)
INSERT = text(
    "INSERT INTO interactions (project, source, question, answer, prompt_tokens, "
    "completion_tokens, timestamp, status, user_id, output_media) VALUES "
    "('p', 's', 'q', 'a', 0, 0, '2026-12-01T00:00:00', 'success', :user_id, :media)"
)
#: One step: 042 -> 041 (the guard under test is 042's own downgrade).
BELOW_042 = "12128bc04e08"


class Lane:
    """One database, migrated to head by a non-superuser owner; a second, non-owner role."""

    def __init__(self, admin_url: str, stack: contextlib.ExitStack) -> None:
        tag = uuid.uuid4().hex[:10]
        self.db, self.owner, self.other = f"m042_{tag}", f"owner_{tag}", f"other_{tag}"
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

    def write_rows(self, image_rows: int, plain_rows: int = 1) -> None:
        """Rows of ANOTHER user, written the way the service does (identity bound)."""
        with self.as_owner.begin() as conn:
            conn.execute(text("SELECT set_config('app.current_user_id', 'u1', true)"))
            for index in range(image_rows + plain_rows):
                media = MEDIA if index < image_rows else None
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
        lane.write_rows(image_rows=2)
        assert lane.scalar(IMAGE_ROWS) == 2, "control: the rows exist"
        assert lane.scalar(IMAGE_ROWS, lane.as_owner) == 0, "why a plain count fails"
        with pytest.raises(RuntimeError, match="2 rows record an image"):
            lane.migrate(lane.as_owner, "downgrade", BELOW_042)


class TestForceIsRestored:
    def test_after_a_refused_downgrade_nothing_changed(self, lane: Lane) -> None:
        lane.write_rows(image_rows=2)
        with pytest.raises(RuntimeError, match="refusing to drop"):
            lane.migrate(lane.as_owner, "downgrade", BELOW_042)
        assert lane.state() == {
            "column": True,
            "forced": True,
            "at_head": True,
            "rows": 3,
        }
        assert lane.scalar(IMAGE_ROWS) == 2
        assert lane.scalar(IMAGE_ROWS, lane.as_owner) == 0, "the policy filters again"

    def test_after_a_successful_downgrade_force_is_on_again(self, lane: Lane) -> None:
        lane.write_rows(image_rows=0)
        lane.migrate(lane.as_owner, "downgrade", BELOW_042)
        assert lane.state() == {
            "column": False,
            "forced": True,
            "at_head": False,
            "rows": 1,
        }
        assert lane.scalar("SELECT count(*) FROM interactions", lane.as_owner) == 0


class TestNonOwnerFailsClosed:
    @pytest.mark.parametrize("image_rows", [0, 2])
    def test_a_role_that_does_not_own_the_table_changes_nothing(
        self, lane: Lane, image_rows: int
    ) -> None:
        lane.write_rows(image_rows=image_rows)
        before = lane.state()
        with pytest.raises(ProgrammingError, match="must be owner of table"):
            lane.migrate(lane.as_other, "downgrade", BELOW_042)
        assert lane.state() == before
        assert before["column"] is True and before["forced"] is True
        assert lane.scalar(IMAGE_ROWS) == image_rows


class TestNeuterMechanism:
    """What the guard's count does on THIS server with FORCE left on (the premise of the
    spec's predicted neuter and of gate r3 O3's correction)."""

    def test_with_force_on_row_security_off_makes_the_owners_count_raise(
        self, lane: Lane
    ) -> None:
        lane.write_rows(image_rows=1)
        with pytest.raises(ProgrammingError, match="row-level security"):
            with lane.as_owner.begin() as conn:
                conn.execute(text("SET LOCAL row_security = off"))
                conn.execute(text(IMAGE_ROWS))

    def test_with_force_lifted_the_same_count_sees_every_row(self, lane: Lane) -> None:
        lane.write_rows(image_rows=1)
        with lane.as_owner.begin() as conn:
            conn.execute(text("ALTER TABLE interactions NO FORCE ROW LEVEL SECURITY"))
            conn.execute(text("SET LOCAL row_security = off"))
            assert conn.execute(text(IMAGE_ROWS)).scalar_one() == 1
            conn.execute(text("ALTER TABLE interactions FORCE ROW LEVEL SECURITY"))

    def test_with_both_dropped_the_owners_count_is_zero(self, lane: Lane) -> None:
        """The mechanism that makes the guard pass and the drop happen: no FORCE lift
        AND no ``row_security = off`` (what the 040 test's neuter edits remove)."""
        lane.write_rows(image_rows=1)
        assert lane.scalar(IMAGE_ROWS, lane.as_owner) == 0
