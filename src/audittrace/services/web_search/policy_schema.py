"""The read-policy document (ADDENDUM-1 section 4.2): exactly three keys,
``{"schema": 1, "read_pages": bool, "hosts": ["*"] | [exact DNS names] | []}``."""

from __future__ import annotations

import re
from typing import Any

from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.schema import ConfigSchema
from audittrace.services.web_search.engine_names import engine_list

PolicyValue = tuple[bool, tuple[str, ...], tuple[str, ...] | None]

SCHEMA = 1
MAX_HOSTS = 500
MAX_HOST_BYTES = 127
_KEYS = frozenset({"schema", "read_pages", "hosts"})
_OPTIONAL = frozenset({"engines"})
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _host(name: Any) -> str:
    """An exact, lowercase, A-label DNS name: no wildcard, IP literal, port, trailing dot,
    scheme or upper case; the last label is not purely numeric."""
    if not isinstance(name, str) or not 0 < len(name) <= MAX_HOST_BYTES:
        raise SchemaError("hosts holds a value that is not a DNS name")
    labels = name.split(".")
    if not all(_LABEL.match(label) for label in labels) or labels[-1].isdigit():
        raise SchemaError("hosts holds a value that is not an exact lowercase DNS name")
    return name


class ReadPolicySchema(ConfigSchema[PolicyValue]):
    """The value is ``(read_pages, hosts, engines)``; ``hosts`` is ``("*",)`` for every public
    host and ``engines`` is ``None`` unless the document carries the optional ``engines`` key."""

    def parse(self, document: Any) -> PolicyValue:
        if (
            not isinstance(document, dict)
            or not _KEYS <= set(document) <= _KEYS | _OPTIONAL
        ):
            raise SchemaError(
                "the document must be an object with the three keys and at most engines"
            )
        engines: tuple[str, ...] | None = None
        if "engines" in document:
            try:
                engines = engine_list(document["engines"])
            except ValueError as exc:
                raise SchemaError(str(exc)) from None
        schema = document["schema"]
        if type(schema) is not int or schema != SCHEMA:
            raise SchemaError("schema must be 1")
        read_pages = document["read_pages"]
        if not isinstance(read_pages, bool):
            raise SchemaError("read_pages must be true or false")
        hosts = document["hosts"]
        if not isinstance(hosts, list) or len(hosts) > MAX_HOSTS:
            raise SchemaError("hosts must be a list of at most 500 names")
        if hosts == ["*"]:
            return read_pages, ("*",), engines
        names = tuple(_host(h) for h in hosts)
        if len(set(names)) != len(names):
            raise SchemaError("hosts holds a duplicate")
        return read_pages, names, engines
