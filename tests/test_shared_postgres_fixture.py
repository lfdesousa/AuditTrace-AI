"""``shared_postgres_url``: env first, else ONE throwaway container, else FAIL.

Drives the fixture's generator with a recorded stand-in for ``ephemeral_postgres`` so
no container is started.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

import pytest

from tests import conftest


def _recorder(calls: list[tuple[str, ...]], events: list[str], url: str = "dsn://x"):
    @contextlib.contextmanager
    def fake(prefix: str, password: str, db: str) -> Iterator[str]:
        calls.append((prefix, db))
        events.append("start")
        try:
            yield url
        finally:
            events.append("stop")

    return fake


def test_the_env_url_wins_and_nothing_is_started(monkeypatch: pytest.MonkeyPatch):
    """Neuter: ignore the env var -> a container is started although CI gave one."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setenv("AUDITTRACE_TEST_POSTGRES_URL", "postgresql+psycopg2://ci/db")
    monkeypatch.setattr(conftest, "ephemeral_postgres", _recorder(calls, []))
    assert list(conftest._shared_postgres_url_gen()) == ["postgresql+psycopg2://ci/db"]
    assert calls == []


def test_without_env_one_container_lives_exactly_as_long_as_the_fixture(
    monkeypatch: pytest.MonkeyPatch,
):
    """Neuter: start it without the context manager -> no ``stop`` event.
    Pinned to CI's shape: database ``audittrace`` and the ``audittrace-shared-pg-`` name
    the neuter watch lists."""
    calls: list[tuple[str, ...]] = []
    events: list[str] = []
    monkeypatch.delenv("AUDITTRACE_TEST_POSTGRES_URL", raising=False)
    monkeypatch.setattr(conftest, "ephemeral_postgres", _recorder(calls, events))
    gen = conftest._shared_postgres_url_gen()
    assert next(gen) == "dsn://x"
    assert events == ["start"]
    with pytest.raises(StopIteration):
        next(gen)
    assert events == ["start", "stop"]
    assert calls == [("audittrace-shared-pg-", "audittrace")]


def test_no_docker_and_no_env_is_a_failure_never_a_skip(
    monkeypatch: pytest.MonkeyPatch,
):
    """Neuter: ``pytest.skip`` instead of ``pytest.fail`` -> ``Skipped`` is raised."""

    @contextlib.contextmanager
    def unavailable(_p: str, _w: str, _d: str) -> Iterator[str]:
        raise RuntimeError("Docker unavailable")
        yield ""  # pragma: no cover

    monkeypatch.delenv("AUDITTRACE_TEST_POSTGRES_URL", raising=False)
    monkeypatch.setattr(conftest, "ephemeral_postgres", unavailable)
    with pytest.raises(pytest.fail.Exception) as raised:
        next(conftest._shared_postgres_url_gen())
    assert "Docker unavailable" in str(raised.value)
