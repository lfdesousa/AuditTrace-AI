"""B6 WEB-SEARCH-AUDITED migration 043 (``interactions.web_search``) -- identity, shape and the
downgrade guard on SQLite (the mirror of ``tests/test_alembic_output_media.py``).

Neuters (each alone): drop the guard's count (``recorded = 0``) -> the refusal tests RED;
raise only a warning for the offline downgrade -> the offline test RED; change the seed or
the parent -> the identity test RED.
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

MODULE = "audittrace.migrations.versions.043_add_interactions_web_search"
SEED = "web search audited migration interactions web_search"
REVISION = "40953f3f6624"
REV_042 = "540bf1e591bf"
RECORD = '{"version":1,"provider":"searxng"}'
INSERT = text(
    "INSERT INTO interactions (project, source, question, answer, prompt_tokens, "
    "completion_tokens, timestamp, status, web_search) VALUES "
    "('p', 's', 'q', 'a', 0, 0, '2026-12-15T00:00:00', 'success', :record)"
)


def _cfg() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", "sqlite://")
    return cfg


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return create_engine(f"sqlite:///{tmp_path / 'web_search.db'}", echo=False)


def _migrate(engine: Engine, step: str) -> None:
    cfg = _cfg()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        if step == "head":
            command.upgrade(cfg, "head")
        else:
            command.downgrade(cfg, step)


def _columns(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return {c["name"] for c in inspect(conn).get_columns("interactions")}


def test_the_revision_id_is_the_documented_sha256_prefix() -> None:
    assert hashlib.sha256(SEED.encode()).hexdigest()[:12] == REVISION


def test_043_is_the_single_head_on_042() -> None:
    script = ScriptDirectory.from_config(_cfg())
    assert script.get_heads() == ["2c76397a4a7d"]  # 044 (IR-1), on 043
    images = script.get_revision("2c76397a4a7d")
    assert images is not None and images.down_revision == REVISION
    module = importlib.import_module(MODULE)
    assert (module.revision, module.down_revision) == (REVISION, REV_042)


def test_upgrade_adds_one_nullable_column(engine: Engine) -> None:
    _migrate(engine, "head")
    with engine.connect() as conn:
        column = next(
            c
            for c in inspect(conn).get_columns("interactions")
            if c["name"] == "web_search"
        )
    assert column["nullable"] is True and column["default"] is None


def test_downgrade_refuses_while_a_row_records_a_search(engine: Engine) -> None:
    _migrate(engine, "head")
    with engine.begin() as conn:
        conn.execute(INSERT, {"record": None})
        conn.execute(INSERT, {"record": RECORD})
    before = _columns(engine)
    with pytest.raises(RuntimeError, match=r"web_search.*\b1 row"):
        _migrate(engine, REV_042)
    assert _columns(engine) == before and "web_search" in before


def test_downgrade_drops_the_column_when_no_row_records_a_search(
    engine: Engine,
) -> None:
    _migrate(engine, "head")
    with engine.begin() as conn:
        conn.execute(INSERT, {"record": None})
    _migrate(engine, REV_042)
    assert "web_search" not in _columns(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM interactions")).scalar_one() == 1


def test_an_offline_downgrade_refuses_and_emits_no_drop(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(_cfg(), f"{REVISION}:{REV_042}", sql=True)
    emitted = capsys.readouterr().out.lower()
    assert f"downgrade {REVISION} -> {REV_042}" in emitted, "control: the step ran"
    assert "drop" not in emitted
