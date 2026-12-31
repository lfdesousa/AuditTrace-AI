"""Test rig of the I3 runtime model catalogue: the switch on, a fake object, a fake model server."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator

import pytest

from audittrace import config as config_module
from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.request_limits import policy as request_limits
from audittrace.services.request_limits.value import DEFAULTS, FIELDS
from audittrace.services.runtime_config import store
from tests._web_search_rig import FakePolicyObject, sha256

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


def limits_document(**over: int) -> bytes:
    """A request-limits policy document: the defaults with ``over`` changed."""
    values = {name: getattr(DEFAULTS, name) for name in FIELDS}
    return json.dumps({"version": 1, **values, **over}).encode()


class CatalogueObject(FakePolicyObject):
    """The bucket: the catalogue object (``data``, counted) and, under its own key, the
    request-limits policy (``limits``, None: no policy stored; not counted)."""

    limits: bytes | None = None

    def stat_object(self, key: str) -> str | None:
        if key == request_limits.POLICY_KEY:
            return None if self.limits is None else f'"{sha256(self.limits)[:32]}"'
        return super().stat_object(key)

    def read_object(self, key: str, max_bytes: int) -> bytes:
        if key == request_limits.POLICY_KEY:
            assert self.limits is not None
            return self.limits[: max_bytes + 1]
        return super().read_object(key, max_bytes)


def forget_limits() -> None:
    """A process that has read no request-limits policy."""
    request_limits.READER.reset()
    request_limits.HELD.reset()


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
) -> Iterator[CatalogueObject]:
    """The switch on, the object ``data``; the singleton forgets everything before and after."""
    fake = CatalogueObject(data)
    monkeypatch.setattr(store, "stat_object", fake.stat_object)
    monkeypatch.setattr(store, "read_object", fake.read_object)
    catalogue_module.CATALOGUE.reset()
    forget_limits()
    with contextlib.ExitStack() as stack:
        stack.callback(catalogue_module.CATALOGUE.reset)
        stack.callback(forget_limits)
        stack.enter_context(
            settings_env(
                monkeypatch,
                AUDITTRACE_MODEL_CATALOGUE_ENABLED="true",
                AUDITTRACE_MODEL_CATALOGUE_SEED=json.dumps(list(seed)),
                **env,
            )
        )
        yield fake
