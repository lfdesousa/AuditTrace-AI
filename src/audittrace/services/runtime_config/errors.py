"""The one error a schema raises."""

from __future__ import annotations


class SchemaError(ValueError):
    """The document is JSON but not what the schema accepts (unknown key, wrong type,
    a bound exceeded). The reader maps it to the ``invalid_schema`` outcome."""
