"""image ingest: create ``image_items`` and ``image_scan_tracking`` (IR-1)

Revision ID: 2c76397a4a7d
Revises: 40953f3f6624
Create Date: 2026-12-27 00:00:00.000000

The revision id is ``sha256("image ingest migration image_items
image_scan_tracking")[:12]``. Both tables are new: no existing row is touched.

``image_items`` has forced row-level security (read own or corpus rows; insert and
update own rows only) and no DELETE for the application role. ``image_scan_tracking``
has no row-level security, on purpose: the verdict consumer reads the owner from it
before it can bind one. The application role may insert and read it and may update
only its two progress columns.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "2c76397a4a7d"
down_revision: str | Sequence[str] | None = "40953f3f6624"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OUTCOMES = (
    "'valid', 'missing', 'unreadable', 'invalid_json', 'invalid_schema', "
    "'too_large', 'stale'"
)
_OWNER = "owner_user_id = current_setting('app.current_user_id', true)"
_APP_ROLE_GRANTS = (
    "REVOKE DELETE ON image_items FROM audittrace_app",
    "REVOKE DELETE, UPDATE ON image_scan_tracking FROM audittrace_app",
    "GRANT UPDATE (published_at_ms, settled_at_ms) ON image_scan_tracking TO audittrace_app",
)


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _create_tables() -> None:
    def _text(name: str, size: int, **kwargs: Any) -> sa.Column[Any]:
        return sa.Column(name, sa.String(size), **kwargs)

    def _big(name: str, **kwargs: Any) -> sa.Column[Any]:
        return sa.Column(name, sa.BigInteger(), **kwargs)

    op.create_table(
        "image_items",
        _text("id", 36, primary_key=True),
        _text("owner_user_id", 36, nullable=False),
        _text("tier", 16, nullable=False, server_default="private"),
        _text("state", 32, nullable=False),
        _text("refusal_code", 64),
        _text("source_uri", 1024),
        _text("source_name", 64, nullable=False, server_default="builtin-s3"),
        _text("sources_outcome", 16, nullable=False),
        sa.Column("sources_sha256", sa.CHAR(64)),
        _text("sources_etag", 128),
        sa.Column(
            "sources_served_from_cache",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("policy_sha256", sa.CHAR(64)),
        sa.Column("sha256_original", sa.CHAR(64), nullable=False),
        sa.Column("sha256_clean", sa.CHAR(64)),
        sa.Column("sha256_thumbnail", sa.CHAR(64)),
        sa.Column("phash", sa.CHAR(16)),
        _text("detected_format", 16),
        _text("clean_format", 16),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        _big("bytes_original", nullable=False),
        _big("bytes_clean"),
        sa.Column("warnings", sa.Text()),
        _text("trace_id", 64),
        _big("created_at_ms", nullable=False),
        _big("modified_at_ms", nullable=False),
        _big("deleted_at_ms"),
        _text("deleted_by_user_id", 36),
        _big("rights_expires_at_ms"),
        _big("indexed_at_ms"),
        _big("index_attempts", nullable=False, server_default="0"),
        _big("index_failed_at_ms"),
        _text("index_failure_code", 64),
        sa.CheckConstraint("tier IN ('private', 'corpus')", name="ck_image_items_tier"),
        sa.CheckConstraint(
            f"sources_outcome IN ({_OUTCOMES})", name="ck_image_items_sources_outcome"
        ),
    )
    op.create_table(
        "image_scan_tracking",
        sa.Column(
            "scan_id",
            sa.String(36),
            sa.ForeignKey("image_items.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        _text("owner_user_id", 36, nullable=False),
        _big("created_at_ms", nullable=False),
        _big("published_at_ms"),
        _big("settled_at_ms"),
    )
    op.create_index(
        "ix_image_scan_tracking_open",
        "image_scan_tracking",
        ["created_at_ms"],
        postgresql_where=sa.text("settled_at_ms IS NULL"),
        sqlite_where=sa.text("settled_at_ms IS NULL"),
    )


def upgrade() -> None:
    _create_tables()
    if not _is_postgres():
        return
    op.execute("ALTER TABLE image_items ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE image_items FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY image_items_read ON image_items FOR SELECT "
        f"USING (tier = 'corpus' OR {_OWNER})"
    )
    op.execute(
        "CREATE POLICY image_items_insert ON image_items FOR INSERT "
        f"WITH CHECK ({_OWNER})"
    )
    op.execute(
        "CREATE POLICY image_items_update ON image_items FOR UPDATE "
        f"USING ({_OWNER}) WITH CHECK ({_OWNER})"
    )
    for grant in _APP_ROLE_GRANTS:
        op.execute(
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
            f"'audittrace_app') THEN {grant}; END IF; END $$"
        )


def downgrade() -> None:
    """Refuses while any image row exists: dropping the table destroys the manifest."""
    if _is_postgres():
        op.execute("ALTER TABLE image_items NO FORCE ROW LEVEL SECURITY")
    rows = op.get_bind().execute(sa.text("SELECT count(*) FROM image_items")).scalar()
    if rows:
        raise RuntimeError(f"downgrade refused: image_items holds {rows} rows")
    op.drop_table("image_scan_tracking")
    op.drop_table("image_items")
