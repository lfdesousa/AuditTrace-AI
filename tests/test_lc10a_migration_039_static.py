"""LC-10a AC-10 (SQLite / static leg): the session_id migration's identity.

No Postgres here (layer U); the Postgres leg lives in
``tests/integration/test_lc10a_session_recall.py``.

Neuters: change ``down_revision`` -> chain tests RED; drop the column or the
index from ``upgrade`` -> the text and SQLite-upgrade tests RED; drop either
from ``downgrade`` -> the downgrade test RED.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

_REPO = Path(__file__).resolve().parent.parent
_MIGRATIONS = _REPO / "src" / "audittrace" / "migrations"
_FILE = _MIGRATIONS / "versions" / "039_session_memory_items_session_id.py"
_REVISION = "5b4bd766374f"
_040 = "ae606b421cf9"  # 040_add_interactions_input_media.py
_041 = "12128bc04e08"  # 041_console_evidence_correlation_and_recall_matches.py
_HEAD = "540bf1e591bf"  # 042_add_interactions_output_media.py (IMAGES-AUDITED)
_NEW_HEAD = "40953f3f6624"  # 043_add_interactions_web_search.py (B6 WEB-SEARCH-AUDITED)
_IMAGES_HEAD = "2c76397a4a7d"  # 044_create_image_items_and_scan_tracking.py (IR-1)
_PARENT = "c76f1b005b75"
_INDEX = "ix_session_memory_items_user_session"


def _script() -> ScriptDirectory:
    cfg = Config(str(_REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(_MIGRATIONS))
    return ScriptDirectory.from_config(cfg)


def test_file_exists() -> None:
    assert _FILE.is_file()


def test_revision_id_is_the_documented_sha256_prefix() -> None:
    seed = "lc10a migration session_memory_items session_id"
    assert hashlib.sha256(seed.encode()).hexdigest()[:12] == _REVISION


def test_single_head_sits_on_039_and_039_is_parented_on_034() -> None:
    # LIBRECHAT-IMAGE-SLICE: migration 040 sits on 039; CONSOLE-AUDIT-EVIDENCE: 041
    # (``_HEAD``) sits on 040. 039 is no longer the head; every other part of the
    # original assertion is kept (still ONE head, 039 still parented on 034).
    script = _script()
    assert script.get_heads() == [_IMAGES_HEAD]
    images = script.get_revision(_IMAGES_HEAD)
    assert images is not None and images.down_revision == _NEW_HEAD
    newest = script.get_revision(_NEW_HEAD)
    assert newest is not None and newest.down_revision == _HEAD
    head = script.get_revision(_HEAD)
    assert head is not None and head.down_revision == _041
    mid41 = script.get_revision(_041)
    assert mid41 is not None and mid41.down_revision == _040
    mid = script.get_revision(_040)
    assert mid is not None and mid.down_revision == _REVISION
    rev = script.get_revision(_REVISION)
    assert rev is not None and rev.down_revision == _PARENT


def test_column_and_index_appear_in_the_file() -> None:
    text = _FILE.read_text(encoding="utf-8")
    assert '"session_id"' in text and "String(length=255)" in text
    assert text.count(_INDEX) >= 2  # created in upgrade, dropped in downgrade
    assert "created_at_ms DESC" in text
    code = text.split('"""', 2)[2]
    assert "_is_postgres" not in code and "POLICY" not in code  # R5: no RLS statement


def _run(direction: str, conn: sa.engine.Connection) -> None:
    ctx = MigrationContext.configure(conn)
    module = _script().get_revision(_REVISION).module
    with Operations.context(ctx):
        getattr(module, direction)()


def test_upgrade_then_downgrade_on_sqlite() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE session_memory_items (id VARCHAR(36) PRIMARY KEY, "
                "user_id VARCHAR(36) NOT NULL, created_at_ms BIGINT NOT NULL)"
            )
        )
        _run("upgrade", conn)
        insp = sa.inspect(conn)
        assert "session_id" in {
            c["name"] for c in insp.get_columns("session_memory_items")
        }
        assert _INDEX in {i["name"] for i in insp.get_indexes("session_memory_items")}
        _run("downgrade", conn)
        insp = sa.inspect(conn)
        assert "session_id" not in {
            c["name"] for c in insp.get_columns("session_memory_items")
        }
        assert _INDEX not in {
            i["name"] for i in insp.get_indexes("session_memory_items")
        }
