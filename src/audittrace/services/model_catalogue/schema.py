"""Version 1 of the catalogue document, and the seed that stands in when there is none.

Every rule of ADDENDUM-2 section 4 is refused as a ``SchemaError`` (the reader's
``invalid_schema``). The reserved ``upstream`` field is refused by name
(:class:`UpstreamNotSupportedError`) so the write path can say so. An entry may name a
``tool_call_dialect`` from the closed set of :mod:`.dialects`; absent means off.
Unknown keys and unknown dialects are refused.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from audittrace.services.model_catalogue.dialects import DIALECTS
from audittrace.services.model_catalogue.ids import (
    MAX_ENTRIES,
    MAX_ID_CHARS,
    is_model_id,
    is_text,
)
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.schema import ConfigSchema

VERSION = 1
_TOP_KEYS = frozenset({"version", "models"})
_ENTRY_KEYS = frozenset(
    {
        "id",
        "label",
        "enabled",
        "default",
        "context_length",
        "upstream",
        "tool_call_dialect",
    }
)


class UpstreamNotSupportedError(SchemaError):
    """The document sets ``upstream``: per-model routing is not supported in version 1."""


@dataclass(frozen=True)
class Entry:
    id: str
    label: str | None = None
    enabled: bool = True
    default: bool = False
    context_length: int | None = None
    tool_call_dialect: str | None = None


@dataclass(frozen=True)
class Catalogue:
    entries: tuple[Entry, ...]

    def listed(self) -> tuple[Entry, ...]:
        """The enabled entries, the default first, then in document order."""
        enabled = [entry for entry in self.entries if entry.enabled]
        return tuple(sorted(enabled, key=lambda entry: not entry.default))

    @property
    def default_id(self) -> str:
        return next(entry.id for entry in self.entries if entry.default)

    def dialect_of(self, model: str) -> str | None:
        """The dialect of the ENABLED entry with exactly this id, or None."""
        return next(
            (
                entry.tool_call_dialect
                for entry in self.entries
                if entry.id == model and entry.enabled
            ),
            None,
        )

    def offers(self, model: str) -> bool:
        """Exact, case-sensitive match against an ENABLED entry."""
        return any(entry.id == model and entry.enabled for entry in self.entries)


def _flag(raw: dict[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if type(value) is not bool:
        raise SchemaError(f"{key} must be a boolean")
    return value


def _entry(raw: Any) -> Entry:
    if not isinstance(raw, dict) or not set(raw) <= _ENTRY_KEYS:
        raise SchemaError("an entry is an object with known keys only")
    model_id = raw.get("id")
    if not is_model_id(model_id):
        raise SchemaError("id")
    label = raw.get("label")
    if label is not None and not (is_text(label) and len(label) <= MAX_ID_CHARS):
        raise SchemaError("label")
    context = raw.get("context_length")
    if context is not None and (type(context) is not int or context < 1):
        raise SchemaError("context_length")
    dialect = raw.get("tool_call_dialect")
    if "tool_call_dialect" in raw and not (
        isinstance(dialect, str) and dialect in DIALECTS
    ):
        raise SchemaError("tool_call_dialect")
    return Entry(
        id=str(model_id),
        label=label,
        enabled=_flag(raw, "enabled", True),
        default=_flag(raw, "default", False),
        context_length=context,
        tool_call_dialect=dialect,
    )


class CatalogueSchema(ConfigSchema[Catalogue]):
    def parse(self, document: Any) -> Catalogue:
        if not isinstance(document, dict) or set(document) != _TOP_KEYS:
            raise SchemaError("the document is {version, models}")
        version = document["version"]
        models = document["models"]
        if type(version) is not int or version != VERSION:
            raise SchemaError("version")
        if not isinstance(models, list) or not 1 <= len(models) <= MAX_ENTRIES:
            raise SchemaError(f"models holds 1 to {MAX_ENTRIES} entries")
        entries = tuple(_entry(raw) for raw in models)
        if len({entry.id for entry in entries}) != len(entries):
            raise SchemaError("duplicate id")
        defaults = [entry for entry in entries if entry.default]
        if len(defaults) != 1 or not defaults[0].enabled:
            raise SchemaError("exactly one enabled default")
        if any("upstream" in raw for raw in models):
            raise UpstreamNotSupportedError("upstream is not supported")
        return Catalogue(entries)


SCHEMA = CatalogueSchema()


def seed_catalogue(ids: Sequence[str]) -> Catalogue | None:
    """The seed: the listed ids, the first one default, all enabled. Empty: None."""
    if not ids:
        return None
    return Catalogue(
        tuple(Entry(id=model, default=index == 0) for index, model in enumerate(ids))
    )
