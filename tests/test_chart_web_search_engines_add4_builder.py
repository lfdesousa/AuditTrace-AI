"""B6 ADDENDUM-4 builder additions: the cases the spec's RED files leave unfalsified.

``test_a_malformed_ceiling_fails_the_render[duplicate]`` of the RED file names the engine
host ``html.duckduckgo.com`` that its own ``engineHosts`` does not list, so the render is
refused by the host rule and the duplicate rule is never what turns it red (the neuter
``X2 {{- if has .name $names }} -> {{- if false }}`` reddens no id there). This file asks
the same question with hosts that are consistent, so ONLY the duplicate rule can refuse it.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_chart_web_search_engines_add4 import ENGINES, HOSTS, refused, values


def test_a_duplicate_ceiling_name_is_refused_by_the_duplicate_rule(
    tmp_path: Path,
) -> None:
    engines = [*ENGINES, ENGINES[0]]
    refused(
        tmp_path,
        values(engines=engines, engineHosts=HOSTS),
        'webSearch.searxng.engines: "duckduckgo" is listed twice',
    )


def test_the_same_ceiling_without_the_duplicate_renders(tmp_path: Path) -> None:
    """Control: the failure above is the duplicate, not the hosts."""
    from tests.test_chart_web_search_engines_add4 import render

    assert render(tmp_path, values(engines=ENGINES, engineHosts=HOSTS))
