"""What one provider call answers (ADDENDUM-4)."""

from __future__ import annotations

from dataclasses import dataclass

from audittrace.services.web_search.search_result import SearchResult


@dataclass(frozen=True)
class ProviderAnswer:
    results: list[SearchResult]
    #: Engine names the provider reports, sorted; empty for a provider without engines.
    answered: tuple[str, ...] = ()
    unresponsive: tuple[str, ...] = ()
