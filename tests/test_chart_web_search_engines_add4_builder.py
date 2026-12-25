"""B6 ADDENDUM-4 builder additions: the cases the spec's RED files leave unfalsified.

``test_a_malformed_ceiling_fails_the_render[duplicate]`` of the RED file names the engine
host ``html.duckduckgo.com`` that its own ``engineHosts`` does not list, so the render is
refused by the host rule and the duplicate rule is never what turns it red (the neuter
``X2 {{- if has .name $names }} -> {{- if false }}`` reddens no id there). This file asks
the same question with hosts that are consistent, so ONLY the duplicate rule can refuse it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_chart_web_search import _render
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


def _unicode_blanks() -> list[str]:
    """Every code point ``str.isspace()`` accepts (29 in the BMP) plus the C1 controls.

    RE2 ``\\s`` is ASCII-only, so a contact built on it lets all of these through.
    """
    spaces = [chr(c) for c in range(0x110000) if chr(c).isspace()]
    c1 = [chr(c) for c in range(0x80, 0xA0) if chr(c) not in spaces]
    return spaces + c1


_BLANKS = _unicode_blanks()
_ASCII_BLANKS = {"\t", "\n", "\x0b", "\x0c", "\r", " ", "\x1c", "\x1d", "\x1e", "\x1f"}


@pytest.mark.parametrize("blank", _BLANKS, ids=[f"u{ord(c):04x}" for c in _BLANKS])
@pytest.mark.parametrize("form", ["mailto", "https"])
def test_a_contact_with_unicode_whitespace_or_a_c1_control_fails_the_render(
    tmp_path: Path, blank: str, form: str
) -> None:
    contact = (
        f"mailto:ops{blank}x@example.org"
        if form == "mailto"
        else f"https://example.org/a{blank}b"
    )
    refused(tmp_path, values(contactUrl=contact), "webSearch.searxng.contactUrl")


def test_the_blank_set_covers_the_29_whitespace_code_points_and_the_c1_controls() -> (
    None
):
    spaces = [c for c in _BLANKS if c.isspace()]
    assert len(spaces) == 29
    assert {chr(c) for c in range(0x80, 0xA0)} <= set(_BLANKS)
    assert _ASCII_BLANKS & set(_BLANKS)


def test_a_printable_ascii_contact_still_renders(tmp_path: Path) -> None:
    for contact in ("mailto:ops@example.org", "https://example.org/contact?a=1&b=~"):
        proc = _render(tmp_path, values(contactUrl=contact), "vault.enabled=true")
        assert proc.returncode == 0, proc.stderr[-400:]
