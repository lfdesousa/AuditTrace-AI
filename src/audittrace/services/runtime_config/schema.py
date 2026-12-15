"""The schema a caller hands the reader."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, TypeVar

T = TypeVar("T")


class ConfigSchema[T](ABC):
    """``parse`` turns a decoded JSON document into the caller's value, or raises
    :class:`~audittrace.services.runtime_config.errors.SchemaError`. Unknown keys are the
    schema's to refuse; the reader keeps no partial value."""

    @abstractmethod
    def parse(self, document: Any) -> T:
        """Return the value of ``document`` or raise ``SchemaError``."""
