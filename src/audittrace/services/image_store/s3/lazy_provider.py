"""An object-storage provider built at its first use."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class LazyProvider:
    """Defers building the provider, so a deployment whose storage is not
    configured still starts; every use then fails with the provider's own error
    and nothing is stored (fail closed at the call, not at startup)."""

    def __init__(self, create: Callable[[], Any]) -> None:
        self._create = create
        self._built: Any = None

    def __getattr__(self, name: str) -> Any:
        if self._built is None:
            self._built = self._create()
        return getattr(self._built, name)
