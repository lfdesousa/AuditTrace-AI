"""B6 WEB-SEARCH-AUDITED ADDENDUM-4 delta-1 (A5) -- ``contactUrl`` holds no whitespace and no
control character. Neuter: the shape of ADDENDUM-4 (``[^\\s]``) lets U+0001 and U+007F pass."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_chart_web_search_engines_add4 import refused, values


@pytest.mark.parametrize(
    "contact",
    [
        "mailto:a\x01b@example.org",
        "https://example.org/\x7fcontact",
        "mailto:a\tb@example.org",
        "https://example.org/a\nb",
    ],
    ids=["control-u0001", "control-u007f", "tab", "newline"],
)
def test_a_contact_with_whitespace_or_a_control_character_fails_the_render(
    tmp_path: Path, contact: str
) -> None:
    refused(tmp_path, values(contactUrl=contact), "webSearch.searxng.contactUrl")
