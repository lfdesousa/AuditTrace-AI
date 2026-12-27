"""IMAGES-AUDITED migration 042 (``interactions.output_media``) -- identity, shape and the
downgrade guard on SQLite (the mirror of migration 040's tests).

The PostgreSQL arm (forced row-level security hides other owners' rows from a plain count)
is ``tests/test_alembic_output_media_downgrade_guard_pg.py``.

Neuters (each alone): drop the guard's count (``recorded = 0``) -> the refusal tests RED;
raise only a warning for the offline downgrade -> ``test_an_offline_downgrade_refuses_...``
RED; change the seed or the parent -> the identity test RED.
"""

from __future__ import annotations

import hashlib
import importlib
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect, text

MODULE = "audittrace.migrations.versions.042_add_interactions_output_media"
SEED = "images audited migration interactions output_media"
REVISION = "540bf1e591bf"
REV_041 = "12128bc04e08"
MEDIA = '{"images":[],"upstream_host":"h"}'
INSERT = text(
    "INSERT INTO interactions (project, source, question, answer, prompt_tokens, "
    "completion_tokens, timestamp, status, output_media) VALUES "
    "('p', 's', 'q', 'a', 0, 0, '2026-12-01T00:00:00', 'success', :media)"
)


def _cfg() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", "sqlite://")
    return cfg


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return create_engine(f"sqlite:///{tmp_path / 'output_media.db'}", echo=False)


def _migrate(engine: Engine, step: str) -> None:
    cfg = _cfg()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        if step == "head":
            command.upgrade(cfg, "head")
        else:
            command.downgrade(cfg, step)


def _at_042(engine: Engine) -> None:
    """Head is 043 (B6); the 042 guard is exercised from the 042 state (043 has no search
    rows here, so its own guard passes and SQLite's non-transactional DDL cannot blur the
    column set this file asserts)."""
    _migrate(engine, "head")
    _migrate(engine, REVISION)


def _columns(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return {c["name"] for c in inspect(conn).get_columns("interactions")}


def test_the_revision_id_is_the_documented_sha256_prefix() -> None:
    assert hashlib.sha256(SEED.encode()).hexdigest()[:12] == REVISION


def test_042_is_on_041_and_043_is_the_single_head_on_it() -> None:
    script = ScriptDirectory.from_config(_cfg())
    assert script.get_heads() == ["2c76397a4a7d"]  # 044 (IR-1), on 043
    images = script.get_revision("2c76397a4a7d")
    assert images is not None and images.down_revision == "40953f3f6624"
    child = script.get_revision("40953f3f6624")
    assert child is not None and child.down_revision == REVISION
    module = importlib.import_module(MODULE)
    assert (module.revision, module.down_revision) == (REVISION, REV_041)


def test_upgrade_adds_one_nullable_column(engine: Engine) -> None:
    _migrate(engine, "head")
    with engine.connect() as conn:
        column = next(
            c
            for c in inspect(conn).get_columns("interactions")
            if c["name"] == "output_media"
        )
    assert column["nullable"] is True and column["default"] is None


def test_downgrade_refuses_while_a_row_records_an_image(engine: Engine) -> None:
    _at_042(engine)
    with engine.begin() as conn:
        conn.execute(INSERT, {"media": None})
        conn.execute(INSERT, {"media": MEDIA})
    before = _columns(engine)
    with pytest.raises(RuntimeError, match=r"output_media.*\b1 row"):
        _migrate(engine, REV_041)
    assert _columns(engine) == before and "output_media" in before


def test_downgrade_drops_the_column_when_no_row_records_an_image(
    engine: Engine,
) -> None:
    _at_042(engine)
    with engine.begin() as conn:
        conn.execute(INSERT, {"media": None})
    _migrate(engine, REV_041)
    assert "output_media" not in _columns(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM interactions")).scalar_one() == 1


def test_the_refusal_says_what_would_be_lost(engine: Engine) -> None:
    _at_042(engine)
    with engine.begin() as conn:
        conn.execute(INSERT, {"media": MEDIA})
        conn.execute(INSERT, {"media": MEDIA})
    with pytest.raises(RuntimeError, match=r"2 rows record an image.*content_hash"):
        _migrate(engine, REV_041)


def test_an_offline_downgrade_refuses_and_emits_no_drop(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(_cfg(), f"{REVISION}:{REV_041}", sql=True)
    emitted = capsys.readouterr().out.lower()
    assert f"downgrade {REVISION} -> {REV_041}" in emitted, "control: the step ran"
    assert "drop" not in emitted
