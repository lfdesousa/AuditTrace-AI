"""Fixtures for the LC-10a layer-I module (``test_lc10a_session_recall.py``).

* ``admin_url`` - the postgres:18.3 server: the session fixture
  ``shared_postgres_url`` (``AUDITTRACE_TEST_POSTGRES_URL`` first, then one
  ephemeral container, else it FAILS, never skips);
* ``db`` - a database built by ``alembic upgrade head`` plus its two
  NOSUPERUSER NOBYPASSRLS roles, dropped at teardown;
* ``llama`` - the one substitute: a local HTTP server standing in for the LLM.
"""

from __future__ import annotations

from collections.abc import Iterator
from http.server import ThreadingHTTPServer

import pytest
from sqlalchemy import create_engine, text

from tests.integration._lc10a_support import (
    _APP_ROLE,
    _READER_ROLE,
    _alembic,
    _create_role,
    _Llama,
    fresh_db,
    serving,
)


@pytest.fixture(scope="module")
def admin_url(shared_postgres_url: str) -> str:
    """Server-level DSN (psycopg2): the suite's one shared Postgres (a missing
    Postgres FAILS in ``shared_postgres_url``, never skips)."""
    return shared_postgres_url


@pytest.fixture(scope="module")
def db(admin_url: str) -> Iterator[dict[str, str]]:
    """A migrated database (``alembic upgrade head``) plus the two roles."""
    with fresh_db(admin_url) as url:
        _alembic(url, "upgrade", "head")
        name = url.rsplit("/", 1)[1]
        eng = create_engine(url, isolation_level="AUTOCOMMIT")
        with eng.connect() as c:
            _create_role(
                c,
                _APP_ROLE,
                'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{role}"; '
                'GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO "{role}"',
            )
            _create_role(
                c, _READER_ROLE, 'GRANT SELECT ON session_memory_items TO "{role}"'
            )
        eng.dispose()
        try:
            yield {"admin": url, "name": name}
        finally:
            ceng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
            with ceng.connect() as c:
                c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                for role in (_APP_ROLE, _READER_ROLE):
                    c.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
            ceng.dispose()


@pytest.fixture(scope="module")
def llama() -> Iterator[ThreadingHTTPServer]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _Llama) as srv:
        srv.seen = []  # type: ignore[attr-defined]
        with serving(srv):
            yield srv
