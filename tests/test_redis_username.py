"""F39: every memory-server Redis client authenticates as its own ACL user.

``AUDITTRACE_REDIS_USERNAME`` is passed as ``username=`` at the four client
construction sites (token cache, layer cache, tool-result cache, async-persist
stream). Unset keeps today's behaviour: ``username=None``, i.e. the ``default``
user. Falsifiable: drop the ``username=`` kwarg at any one site and that site's
test goes red.

Mocks: ``from_url`` is replaced by a recorder (no Redis is reached).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import redis
import redis.asyncio

from audittrace import identity
from audittrace.config import Settings, get_settings
from audittrace.services import async_persist as ap
from audittrace.services import layer_cache
from audittrace.tools import cache as tool_cache


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        return object()


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    get_settings.cache_clear()
    identity.reset_token_cache()
    layer_cache.reset_layer_cache()
    tool_cache.reset_tool_result_cache()
    ap._async_persist_redis = None
    yield
    get_settings.cache_clear()
    identity.reset_token_cache()
    layer_cache.reset_layer_cache()
    tool_cache.reset_tool_result_cache()
    ap._async_persist_redis = None


def _build(site: str, monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    rec = _Recorder()
    if site == "async_persist":
        monkeypatch.setattr(ap.AsyncRedis, "from_url", staticmethod(rec))
        ap.get_async_persist_redis()
        return rec
    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(rec))
    if site == "token_cache":
        identity.get_token_cache()
    elif site == "layer_cache":
        layer_cache.get_layer_cache()
    else:
        tool_cache.get_tool_result_cache()
    return rec


SITES = ("token_cache", "layer_cache", "tool_result_cache", "async_persist")


def test_setting_defaults_to_none() -> None:
    assert Settings().redis_username is None


@pytest.mark.parametrize("site", SITES)
def test_username_is_passed_when_set(
    site: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUDITTRACE_REDIS_USERNAME", "memory-server")
    monkeypatch.setenv("AUDITTRACE_REDIS_PASSWORD", "pw-from-vault")
    rec = _build(site, monkeypatch)
    assert len(rec.calls) == 1
    assert rec.calls[0]["username"] == "memory-server"
    assert rec.calls[0]["password"] == "pw-from-vault"


@pytest.mark.parametrize("site", SITES)
def test_unset_keeps_the_default_user(
    site: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AUDITTRACE_REDIS_USERNAME", raising=False)
    rec = _build(site, monkeypatch)
    assert len(rec.calls) == 1
    assert rec.calls[0]["username"] is None
