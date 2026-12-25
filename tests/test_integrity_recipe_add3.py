"""B6 WEB-SEARCH-AUDITED ADDENDUM-3, ruling HASH_INPUTS (operator, 2026-12-16): the served
recipe covers ``web_search`` exactly as stored. RED at a6bdfff7.

The recipe text served under ``integrity.hash_inputs`` re-serialises every OPTIONAL hashed
field that is served as an object. At a6bdfff7 it names two of the three, so a third party
who follows it on a row with a search computes a different hash from the stored one.

* ``follow`` is the third party: stdlib only, and the names it re-serialises are READ OUT OF
  THE TEXT it is given (a different instrument from ``integrity.content_hash`` and from the
  repo's tuples).
* Fixture v5 (``console_evidence_v5_web_search.json``) is the document the evidence route
  serves for a stored search row; it freezes the new text. Fixtures v2 to v4 are never
  edited: every one of them still recomputes under the new text (no existing row moves).
* The identity pin: the tuple named in the served text IS ``_OPTIONAL_CONTENT_FIELDS``. A
  fourth optional field that is not added to the recipe is RED without a new test.

Neuters (each alone MUST redden the named test; ADDENDUM-3 section 4 has the measured table):
* H1 drop ``'web_search'`` from the tuple in the served text ->
  ``test_the_served_text_names_exactly_the_optional_hashed_fields``,
  ``test_a_third_party_reproduces_v5_from_the_served_text`` and
  ``test_the_route_serves_fixture_v5``;
* H3 move ``web_search`` into ``_CONTENT_FIELDS`` (every old row would gain a ``null``) ->
  ``test_no_frozen_fixture_moves``;
* H4 remove the worked example's hash from the guide -> ``TestTheGuide``;
* H5 drop the DEL line from the guide's escaping rule ->
  ``test_the_guide_states_the_whole_escaping_rule``.

Not a neuter of the code but the reason for the recipe: a third party that hashes the served
OBJECT instead of its stored text gets another digest
(``test_the_object_form_of_v5_does_not_reproduce``, GREEN before and after).
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from audittrace import config, integrity
from audittrace.db.models import InteractionRecord as InteractionRow
from audittrace.integrity import content_hash
from audittrace.services.evidence.integrity_view import HASH_INPUTS
from tests._evidence_rig import (
    FIXTURE_V2,
    FIXTURE_V3,
    FIXTURE_V3_IMAGE,
    FIXTURE_V4,
    FIXTURES,
    get,
    load,
    row_from_fixture,
    seed,
)

FIXTURE_V5 = FIXTURES / "console_evidence_v5_web_search.json"
FIXTURE_V5_SHA256 = "88c4d0b795516c1f7620b0a42617da876573490f5853485504aad43e137fdf9f"
GUIDE = (
    Path(__file__).resolve().parent.parent
    / "docs/reference/audittrace/audit-record-integrity.md"
)
READERS_ENV = "AUDITTRACE_EVIDENCE_SERVICE_READERS"


def named_in(text: str) -> tuple[str, ...]:
    """The names a recipe text tells its reader to re-serialise."""
    found = re.search(r"for name in (\([^)]*\))", text)
    if found is None:  # the one-field text of fixtures v2 / v3
        return ("input_media",)
    names: tuple[str, ...] = ast.literal_eval(found.group(1))
    return names


def follow(text: str, interaction: dict[str, Any], hashed_fields: list[str]) -> str:
    """A third party following ``text`` literally, stdlib only."""
    payload = {k: interaction[k] for k in hashed_fields}
    for name in named_in(text):
        if interaction.get(name) is not None:
            payload[name] = json.dumps(
                interaction[name], sort_keys=True, separators=(",", ":")
            )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_fixture_v5_is_the_frozen_bytes() -> None:
    data = FIXTURE_V5.read_bytes()
    assert hashlib.sha256(data).hexdigest() == FIXTURE_V5_SHA256
    assert data.isascii()


def test_the_served_text_names_exactly_the_optional_hashed_fields() -> None:
    """The identity pin (never a list typed twice)."""
    assert named_in(HASH_INPUTS) == integrity._OPTIONAL_CONTENT_FIELDS


def test_the_served_text_is_fixture_v5s() -> None:
    assert load(FIXTURE_V5)["integrity"]["hash_inputs"] == HASH_INPUTS


def test_fixture_v5_is_a_search_row_with_text_outside_ascii() -> None:
    fixture = load(FIXTURE_V5)
    interaction = fixture["interaction"]
    assert interaction["event_class"] == "web_search"
    assert fixture["integrity"]["hashed_fields"] == [
        *integrity._CONTENT_FIELDS,
        "web_search",
    ]
    assert interaction["input_media"] is None and interaction["output_media"] is None
    record = json.dumps(interaction["web_search"], ensure_ascii=False)
    assert any(ord(c) > 0xFFFF for c in record) and chr(0x2028) in record
    # delta-1 (gate S2): a tab and a newline, as web snippets hold them
    snippet = interaction["web_search"]["results"][0]["snippet"]
    assert "\t" in snippet and "\n" in snippet
    assert '\\"' in record and "\\\\" in record


def test_a_third_party_reproduces_v5_from_its_own_text() -> None:
    """GREEN at base: the fixture is self-consistent (its text, its row, its hash)."""
    fixture = load(FIXTURE_V5)
    served = fixture["integrity"]
    assert (
        follow(served["hash_inputs"], fixture["interaction"], served["hashed_fields"])
        == served["content_hash"]
    )
    assert served["recomputed"] == "match"


def test_a_third_party_reproduces_v5_from_the_served_text() -> None:
    """The defect, as a test: the text the SERVER serves must reproduce the row."""
    fixture = load(FIXTURE_V5)
    served = fixture["integrity"]
    assert (
        follow(HASH_INPUTS, fixture["interaction"], served["hashed_fields"])
        == served["content_hash"]
    )


def test_the_repo_hash_of_v5_is_the_fixtures() -> None:
    """GREEN at base: the stored hash is the repo's own, over the STORED text."""
    fixture = load(FIXTURE_V5)
    stored = dict(fixture["interaction"])
    stored["web_search"] = json.dumps(
        stored["web_search"], sort_keys=True, separators=(",", ":")
    )
    assert content_hash(stored) == fixture["integrity"]["content_hash"]


def test_the_object_form_of_v5_does_not_reproduce() -> None:
    """GREEN at base: hashing the served object instead of its stored text is a mismatch."""
    fixture = load(FIXTURE_V5)
    assert content_hash(fixture["interaction"]) != fixture["integrity"]["content_hash"]


@pytest.mark.parametrize(
    "path",
    [FIXTURE_V2, FIXTURE_V3, FIXTURE_V3_IMAGE, FIXTURE_V4],
    ids=lambda p: p.name,
)
def test_no_frozen_fixture_moves(path: Path) -> None:
    """GREEN at base and after: a row without a search hashes exactly as before, under its
    own frozen text, under the served text and under fixture v5's text."""
    fixture = load(path)
    interaction, served = fixture["interaction"], fixture["integrity"]
    assert "web_search" not in served["hashed_fields"]
    for text in (
        served["hash_inputs"],
        HASH_INPUTS,
        load(FIXTURE_V5)["integrity"]["hash_inputs"],
    ):
        assert (
            follow(text, interaction, served["hashed_fields"]) == served["content_hash"]
        )
    stored = dict(interaction)
    for name in integrity._OPTIONAL_CONTENT_FIELDS:
        if stored.get(name) is not None:
            stored[name] = json.dumps(
                stored[name], sort_keys=True, separators=(",", ":")
            )
    assert content_hash(stored) == served["content_hash"]


def test_the_frozen_fixtures_are_the_bytes_they_were() -> None:
    assert {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (FIXTURE_V2, FIXTURE_V3, FIXTURE_V3_IMAGE, FIXTURE_V4)
    } == {
        "console_evidence_v2.json": "24990751beecbc7fdd8bc5b77bb74014611ac7a7fb302c96f9ffc4d00f906c4c",
        "console_evidence_v3.json": "e444ce53dd0fe315ecc76b8321a5341039534bbdeaf6fb1383714d8bdc8c1001",
        "console_evidence_v3_image.json": "2dae13bd8010ea6a2649ca3e15c5d6fe957204b01b6373a3123cb5794c989864",
        "console_evidence_v4_image_output.json": "1b7af0f27d9728449c16e7e60ea2d4658fb01375dfba2542405fa404a90a5bbc",
    }


@pytest.fixture
def summariser_readers(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(READERS_ENV, "audittrace_summariser")
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


def row_of_v5(fixture: dict[str, Any]) -> InteractionRow:
    return row_from_fixture(
        fixture,
        web_search=json.dumps(
            fixture["interaction"]["web_search"], sort_keys=True, separators=(",", ":")
        ),
    )


async def test_the_route_serves_fixture_v5(
    client: Any, summariser_readers: Any
) -> None:
    """The whole document, as an EQUALITY (``created_at`` apart: SQLite drops the zone)."""
    fixture = load(FIXTURE_V5)
    await seed(row_of_v5(fixture))
    mid = fixture["interaction"]["client_message_id"]
    response = get(
        client, f"/evidence/messages/{mid}", fixture["interaction"]["user_id"]
    )
    assert response.status_code == 200, response.text
    body, expected = response.json(), copy.deepcopy(fixture)
    for doc in (body, expected):
        doc["interaction"].pop("created_at")
        for entry in doc["rows"]:
            entry["interaction"].pop("created_at")
    assert body == expected


async def test_the_served_verdict_of_v5_is_a_match_and_a_touched_record_is_not(
    client: Any,
) -> None:
    """GREEN at base: the server-side verdict already covers ``web_search``."""
    fixture = load(FIXTURE_V5)
    touched = copy.deepcopy(fixture["interaction"]["web_search"])
    touched["policy"]["outcome"] = "all"
    await seed(
        row_of_v5(fixture),
        row_from_fixture(
            fixture,
            id=6,
            web_search=json.dumps(touched, sort_keys=True, separators=(",", ":")),
        ),
    )
    user = fixture["interaction"]["user_id"]
    assert (
        get(client, "/evidence/interactions/5", user).json()["integrity"]["recomputed"]
        == "match"
    )
    assert (
        get(client, "/evidence/interactions/6", user).json()["integrity"]["recomputed"]
        == "mismatch"
    )


class TestTheGuide:
    """The public integrity guide carries the recipe; a reader reproduces its example."""

    def _block(self, marker: str, language: str) -> str:
        text = GUIDE.read_text(encoding="utf-8")
        found = re.search(rf"<!-- {marker} -->\n```{language}\n(.*?)\n```", text, re.S)
        assert found is not None, f"the guide has no <!-- {marker} --> block"
        return found.group(1)

    def test_the_guides_recipe_names_exactly_the_optional_hashed_fields(self) -> None:
        recipe = self._block("recipe-optional-fields", "python")
        found = re.search(r"for name in (\([^)]*\))", recipe)
        assert found is not None
        assert ast.literal_eval(found.group(1)) == integrity._OPTIONAL_CONTENT_FIELDS

    def test_the_worked_example_is_reproduced_with_the_stdlib(self) -> None:
        row = json.loads(self._block("example-row-web-search", "json"))
        documented = self._block("example-hash-web-search", "text").strip()
        names = [*integrity._CONTENT_FIELDS, "web_search"]
        assert list(row) == names
        assert follow(HASH_INPUTS, row, names) == documented
        assert follow(load(FIXTURE_V5)["integrity"]["hash_inputs"], row, names) == (
            documented
        )

    def test_the_worked_example_is_the_row_of_fixture_v5(self) -> None:
        fixture = load(FIXTURE_V5)
        assert (
            self._block("example-hash-web-search", "text").strip()
            == fixture["integrity"]["content_hash"]
        )

    def test_the_documented_stored_text_is_the_ascii_form(self) -> None:
        row = json.loads(self._block("example-row-web-search", "json"))
        stored = self._block("example-stored-web-search", "text")
        assert stored == json.dumps(
            row["web_search"], sort_keys=True, separators=(",", ":")
        )
        assert stored.isascii() and "\\ud83c\\udf47" in stored and "\\u2028" in stored
        assert "\\t" in stored and "\\n" in stored

    def test_the_guide_states_the_whole_escaping_rule(self) -> None:
        """Gate S2: the rule a verifier in another language needs, checked against what
        Python's default ``json.dumps`` writes for EVERY code point below U+0250 and a
        sample above. The explicit forms in the guide's block must be exactly the code
        points where Python uses neither the character itself nor the generic escape,
        plus DEL."""
        block = self._block("escaping-rule", "text")
        explicit = {
            int(cp, 16): form
            for cp, form in re.findall(r"^U\+([0-9A-F]{4}) (\S+)$", block, re.M)
        }
        python = {cp: json.dumps(chr(cp))[1:-1] for cp in range(0x80)}
        assert explicit == {
            **{
                cp: form
                for cp, form in python.items()
                if form not in (chr(cp), f"\\u{cp:04x}")
            },
            0x7F: python[0x7F],
        }

        def by_the_rule(cp: int) -> str:
            if cp in explicit:
                return explicit[cp]
            if cp < 0x20:
                return f"\\u{cp:04x}"
            if cp < 0x7F:
                return chr(cp)
            if cp < 0x10000:
                return f"\\u{cp:04x}"
            high, low = divmod(cp - 0x10000, 0x400)
            return f"\\u{0xD800 + high:04x}\\u{0xDC00 + low:04x}"

        for cp in [*range(0x250), 0x2028, 0xFFFF, 0x10000, 0x1F347, 0x10FFFF]:
            assert by_the_rule(cp) == json.dumps(chr(cp))[1:-1], f"U+{cp:04X}"
        for needed in ("U+0000..U+001F", "U+0080", "U+10000", "lower-case"):
            assert needed in block
