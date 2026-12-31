"""Test rig of the I3 runtime model catalogue: the switch on, a fake object, a fake model server."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator

import pytest

from audittrace import config as config_module
from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.runtime_config import store
from tests._web_search_rig import FakePolicyObject

DOC = json.dumps(
    {
        "version": 1,
        "models": [
            {"id": "apertus", "label": "Apertus (Swiss)"},
            {"id": "off-model", "enabled": False},
            {"id": "qwen", "default": True, "context_length": 1000},
        ],
    }
).encode()


@contextlib.contextmanager
def settings_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> Iterator[None]:
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    config_module.get_settings.cache_clear()
    with contextlib.ExitStack() as stack:
        stack.callback(config_module.get_settings.cache_clear)
        yield


@contextlib.contextmanager
def catalogue_on(
    monkeypatch: pytest.MonkeyPatch,
    data: bytes | BaseException | None = DOC,
    seed: tuple[str, ...] = ("seeded",),
    **env: str,
) -> Iterator[FakePolicyObject]:
    """The switch on, the object ``data``; the singleton forgets everything before and after."""
    fake = FakePolicyObject(data)
    monkeypatch.setattr(store, "stat_object", fake.stat_object)
    monkeypatch.setattr(store, "read_object", fake.read_object)
    catalogue_module.CATALOGUE.reset()
    with contextlib.ExitStack() as stack:
        stack.callback(catalogue_module.CATALOGUE.reset)
        stack.enter_context(
            settings_env(
                monkeypatch,
                AUDITTRACE_MODEL_CATALOGUE_ENABLED="true",
                AUDITTRACE_MODEL_CATALOGUE_SEED=json.dumps(list(seed)),
                **env,
            )
        )
        yield fake
