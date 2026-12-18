"""Bytes to one closed outcome (shared by the reader and by a caller that parses a document
it was handed, such as the write path of an operator route)."""

from __future__ import annotations

import json
from typing import Any

from audittrace.services.runtime_config import outcomes
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.schema import ConfigSchema


def decode(data: bytes, schema: ConfigSchema[Any]) -> tuple[str, Any]:
    """``(outcome, value)`` of ``data``: ``invalid_json``, ``invalid_schema`` or ``valid``
    with the schema's value. Size is the caller's check. No partial value is ever returned."""
    try:
        document: Any = json.loads(data.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError and JSONDecodeError are both ValueError
        return outcomes.INVALID_JSON, None
    try:
        return outcomes.VALID, schema.parse(document)
    except SchemaError:
        return outcomes.INVALID_SCHEMA, None
