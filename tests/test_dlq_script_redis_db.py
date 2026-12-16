"""F39 round 12 (A3): ``scripts/audittrace-dlq`` points at the memory-server database.

Round 11 moved the memory server to ``memoryServer.redis.db`` (default 2) and gave db 0
to the console. An operator following the script's example, or its fallback, with
``/0`` would inspect the console's database and find an empty DLQ.
Mocks: none (the script is imported and its pure helper called).
"""

from __future__ import annotations

import importlib.util
import re
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "audittrace-dlq"
MEMORY_DB = "2"


def _load() -> Any:
    loader = SourceFileLoader("audittrace_dlq_r12", str(SCRIPT))
    spec = importlib.util.spec_from_loader("audittrace_dlq_r12", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    loader.exec_module(mod)
    return mod


def test_fallback_url_uses_the_memory_server_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AUDITTRACE_REDIS_URL", raising=False)
    url = _load()._redis_url()
    assert re.fullmatch(r"redis://[^/]+/" + MEMORY_DB, url), url


def test_env_url_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDITTRACE_REDIS_URL", "redis://example:1/7")
    assert _load()._redis_url() == "redis://example:1/7"


def test_docstring_example_uses_the_memory_server_database() -> None:
    doc = _load().__doc__ or ""
    urls = re.findall(r"redis://localhost:\d+/(\d+)", doc)
    assert urls, doc
    assert set(urls) == {MEMORY_DB}, urls
