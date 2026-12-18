"""The read policy as the route sees it: one closed outcome and the hosts it allows."""

from __future__ import annotations

from dataclasses import dataclass

#: The two outcomes under which a page may be read.
READS_PAGES = frozenset({"all", "listed"})


@dataclass(frozen=True)
class ReadPolicy:
    outcome: str
    hosts: tuple[str, ...]
    sha256: str | None
    etag: str | None
    served_from_cache: bool = False
    #: The engine selection of a valid document; ``None`` = none was made.
    engines: tuple[str, ...] | None = None

    @property
    def reads_pages(self) -> bool:
        return self.outcome in READS_PAGES

    def allows(self, host: str) -> bool:
        """``all`` allows every host; ``listed`` only an EXACT name; anything else, none."""
        if self.outcome == "all":
            return True
        return self.outcome == "listed" and host in self.hosts

    def fetch_hosts(self) -> tuple[str, ...]:
        """The ``hosts`` handed to the fetch path: ``("*",)`` for ``all``, the list for
        ``listed``, empty (no host) for every other outcome."""
        if self.outcome == "all":
            return ("*",)
        return self.hosts if self.outcome == "listed" else ()
