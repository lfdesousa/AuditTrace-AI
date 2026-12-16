"""CONSOLE-AUDIT-EVIDENCE WU-A -- the evidence integrity verdict (G4''', G8', G25', AC5').

* G4''' the hashed field set is frozen: ``_CONTENT_FIELDS`` is the 16-tuple,
  ``_OPTIONAL_CONTENT_FIELDS`` is ``("input_media", "output_media")`` (IMAGES-AUDITED
  ADDENDUM-2 section 2: an optional name moves no stored hash; a name moved into
  ``_CONTENT_FIELDS`` would move every one), ``client_message_id`` is in
  neither and ``recall_matches`` is on no hashed path. The hashed WRITERS are pinned by
  measurement (stdlib ``ast`` over ``src/``, a different instrument from the index) as the
  ``InteractionRecord`` / ``InteractionRow`` CONSTRUCTORS that carry the ``content_hash``
  keyword: 5 hashed, 2 unhashed (A7 C1; call sites of ``content_hash`` are NOT the pin,
  the evidence route itself calls it).
* G8' the verdict grid: untouched -> match (with and without ``input_media``, and a
  pre-1.30 row); any hashed field altered, ``input_media`` included -> mismatch; stored
  hash NULL -> unavailable (also a ``memory_access`` / ``security`` row).
* G25' fixtures v3 and v3-image recompute with ``audittrace.integrity.content_hash`` after
  the canonical re-serialisation of ``interaction.input_media`` (A6 section 1).

Neuters (each alone): G4''' append ``client_message_id`` to either tuple ->
``test_client_message_id_is_in_neither_tuple`` RED; add a hashed constructor ->
``test_the_hashed_writer_set_is_pinned_by_constructors`` RED; G8' call
``verify_content_hash`` directly for the NULL row -> ``test_null_hash_is_unavailable_not_
mismatch`` RED (it reads ``mismatch``); compare the stored hash with itself ->
``test_altered_*_is_a_mismatch`` RED; G25' hash the object (``payload["input_media"] =
interaction["input_media"]``) -> ``test_fixture_v3_image_object_form_digest_differs`` documents
it and ``test_fixtures_recompute`` RED; drop the re-serialisation sentence from the served
``hash_inputs`` -> ``test_hash_inputs_text_is_the_fixtures`` RED.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from audittrace import integrity
from audittrace.integrity import content_hash, verify_content_hash
from audittrace.services.evidence.integrity_view import (
    HASH_INPUTS,
    hashed_field_names,
    integrity_block,
)
from tests._evidence_rig import (
    FIXTURE_V2,
    FIXTURE_V3,
    FIXTURE_V3_IMAGE,
    FIXTURE_V4,
    FIXTURE_V5,
    load,
)

SRC = Path(integrity.__file__).parent
FIXTURE_SHA = {
    FIXTURE_V2: "24990751beecbc7fdd8bc5b77bb74014611ac7a7fb302c96f9ffc4d00f906c4c",
    FIXTURE_V3: "e444ce53dd0fe315ecc76b8321a5341039534bbdeaf6fb1383714d8bdc8c1001",
    FIXTURE_V3_IMAGE: "2dae13bd8010ea6a2649ca3e15c5d6fe957204b01b6373a3123cb5794c989864",
    FIXTURE_V4: "1b7af0f27d9728449c16e7e60ea2d4658fb01375dfba2542405fa404a90a5bbc",
    FIXTURE_V5: "88c4d0b795516c1f7620b0a42617da876573490f5853485504aad43e137fdf9f",
}
FROZEN_16 = (
    "project",
    "source",
    "question",
    "answer",
    "prompt_tokens",
    "completion_tokens",
    "timestamp",
    "session_id",
    "model",
    "user_id",
    "status",
    "failure_class",
    "error_detail",
    "duration_ms",
    "trace_id",
    "event_class",
)


@pytest.mark.parametrize("path", sorted(FIXTURE_SHA), ids=lambda p: p.name)
def test_the_fixture_bytes_are_the_frozen_ones(path: Path) -> None:
    assert hashlib.sha256(path.read_bytes()).hexdigest() == FIXTURE_SHA[path]


class TestG4HashedFieldSetIsFrozen:
    def test_the_field_tuples(self) -> None:
        assert integrity._CONTENT_FIELDS == FROZEN_16
        assert integrity._OPTIONAL_CONTENT_FIELDS == (
            "input_media",
            "output_media",
            "web_search",
        )

    def test_client_message_id_is_in_neither_tuple(self) -> None:
        assert "client_message_id" not in integrity._CONTENT_FIELDS
        assert "client_message_id" not in integrity._OPTIONAL_CONTENT_FIELDS

    def test_recall_matches_is_on_no_hashed_path(self) -> None:
        text = (SRC / "integrity.py").read_text()
        assert "recall_matches" not in text
        assert "client_message_id" not in text

    def test_the_correlation_id_does_not_move_a_hash(self) -> None:
        fields: dict[str, Any] = {k: f"v-{k}" for k in FROZEN_16}
        assert content_hash({**fields, "client_message_id": "m"}) == content_hash(
            fields
        )
        assert content_hash({**fields, "recall_matches": [1]}) == content_hash(fields)

    def test_the_hashed_writer_set_is_pinned_by_constructors(self) -> None:
        hashed: list[str] = []
        unhashed: list[str] = []
        for path in sorted(SRC.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name not in {"InteractionRecord", "InteractionRow"}:
                    continue
                keywords = {k.arg for k in node.keywords}
                bucket = hashed if "content_hash" in keywords else unhashed
                bucket.append(str(path.relative_to(SRC)))
        assert len(hashed) == 5, hashed
        assert sorted(unhashed) == [
            "services/memory_audit.py",
            "services/scan_audit_consumer.py",
        ]
        assert "client_message_id" not in (SRC / "integrity.py").read_text()


def _row(fields: dict[str, Any], **over: Any) -> SimpleNamespace:
    row = {
        k: fields.get(k)
        for k in (*FROZEN_16, "input_media", "output_media", "web_search")
    }
    row["content_hash"] = content_hash(fields)
    row.update(over)
    return SimpleNamespace(**row)


BASE: dict[str, Any] = {
    **{k: f"v-{k}" for k in FROZEN_16},
    "prompt_tokens": 3,
    "completion_tokens": 4,
    "duration_ms": 5,
    "failure_class": None,
    "error_detail": None,
    "event_class": None,
}
MEDIA_TEXT = json.dumps(
    {"count": 1, "items": [], "schema": 1}, sort_keys=True, separators=(",", ":")
)


class TestG8VerdictGrid:
    def test_untouched_is_a_match(self) -> None:
        assert integrity_block(_row(BASE))["recomputed"] == "match"

    def test_a_pre_1_30_row_is_a_match(self) -> None:
        """A row written before the column existed has no ``client_message_id``
        attribute at all."""
        row = _row(BASE)
        assert not hasattr(row, "client_message_id")
        assert integrity_block(row)["recomputed"] == "match"

    def test_untouched_image_row_is_a_match(self) -> None:
        fields = {**BASE, "input_media": MEDIA_TEXT}
        assert integrity_block(_row(fields))["recomputed"] == "match"

    @pytest.mark.parametrize("field", FROZEN_16)
    def test_altered_hashed_field_is_a_mismatch(self, field: str) -> None:
        row = _row(BASE)
        old = getattr(row, field)
        setattr(row, field, 99 if isinstance(old, int) else f"{old}-tampered")
        assert integrity_block(row)["recomputed"] == "mismatch"

    def test_altered_input_media_is_a_mismatch(self) -> None:
        row = _row({**BASE, "input_media": MEDIA_TEXT})
        row.input_media = MEDIA_TEXT.replace('"count":1', '"count":2')
        assert integrity_block(row)["recomputed"] == "mismatch"

    def test_untouched_output_row_is_a_match(self) -> None:
        fields = {**BASE, "output_media": MEDIA_TEXT}
        assert integrity_block(_row(fields))["recomputed"] == "match"

    def test_altered_output_media_is_a_mismatch(self) -> None:
        """AC-C1c: the stored text of ``output_media`` is hashed."""
        row = _row({**BASE, "output_media": MEDIA_TEXT})
        row.output_media = MEDIA_TEXT.replace('"count":1', '"count":2')
        assert integrity_block(row)["recomputed"] == "mismatch"

    def test_output_media_added_after_the_fact_is_a_mismatch(self) -> None:
        """AC-C1c: a row hashed WITHOUT it that later carries one no longer matches."""
        row = _row(BASE)
        row.output_media = MEDIA_TEXT
        assert integrity_block(row)["recomputed"] == "mismatch"

    def test_output_media_none_hashes_as_the_key_absent(self) -> None:
        assert content_hash({**BASE, "output_media": None}) == content_hash(BASE)
        assert content_hash({**BASE, "output_media": MEDIA_TEXT}) != content_hash(BASE)

    def test_an_image_added_after_the_fact_is_a_mismatch(self) -> None:
        row = _row(BASE)
        row.input_media = MEDIA_TEXT
        assert integrity_block(row)["recomputed"] == "mismatch"

    @pytest.mark.parametrize(
        "over",
        [{}, {"event_class": "security"}, {"event_class": "memory_access"}],
        ids=["plain", "security", "memory-audit"],
    )
    def test_null_hash_is_unavailable_not_mismatch(self, over: dict[str, Any]) -> None:
        row = _row({**BASE, **over}, content_hash=None, **over)
        block = integrity_block(row)
        assert block["recomputed"] == "unavailable"
        assert block["content_hash"] is None
        assert verify_content_hash(row) is False  # the neuter's reading: "mismatch"

    def test_hashed_fields_are_emitted_from_the_tuples(self) -> None:
        assert hashed_field_names(_row(BASE)) == list(integrity._CONTENT_FIELDS)
        with_input = _row({**BASE, "input_media": MEDIA_TEXT})
        assert hashed_field_names(with_input) == [
            *integrity._CONTENT_FIELDS,
            "input_media",
        ]
        with_output = _row({**BASE, "output_media": MEDIA_TEXT})
        assert hashed_field_names(with_output) == [
            *integrity._CONTENT_FIELDS,
            "output_media",
        ]
        with_both = _row(
            {**BASE, "input_media": MEDIA_TEXT, "output_media": MEDIA_TEXT}
        )
        assert hashed_field_names(with_both) == [
            *integrity._CONTENT_FIELDS,
            "input_media",
            "output_media",
        ]
        with_all = _row(
            {
                **BASE,
                "input_media": MEDIA_TEXT,
                "output_media": MEDIA_TEXT,
                "web_search": MEDIA_TEXT,
            }
        )
        assert hashed_field_names(with_all) == [
            *integrity._CONTENT_FIELDS,
            *integrity._OPTIONAL_CONTENT_FIELDS,
        ]

    def test_the_block_serves_the_recipe_text(self) -> None:
        assert integrity_block(_row(BASE))["hash_inputs"] == HASH_INPUTS


def _third_party_hash(interaction: dict[str, Any], hashed_fields: list[str]) -> str:
    """The recipe served in ``integrity.hash_inputs``, stdlib only (a different
    instrument from ``integrity.content_hash``): the two-field form of fixture v4."""
    payload = {k: interaction[k] for k in hashed_fields}
    for name in ("input_media", "output_media"):
        if interaction.get(name) is not None:
            payload[name] = json.dumps(
                interaction[name], sort_keys=True, separators=(",", ":")
            )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _repo_hash(fixture: dict[str, Any], *, canonical_media: bool) -> str:
    interaction = dict(fixture["interaction"])
    for name in ("input_media", "output_media"):
        if interaction.get(name) is not None and canonical_media:
            interaction[name] = json.dumps(
                interaction[name], sort_keys=True, separators=(",", ":")
            )
    return content_hash(interaction)


@pytest.mark.parametrize(
    "path", [FIXTURE_V3, FIXTURE_V3_IMAGE, FIXTURE_V4], ids=lambda p: p.name
)
def test_fixtures_recompute(path: Path) -> None:
    """G25'. Both recipes (repo module, stdlib) reproduce the served hash."""
    fixture = load(path)
    served = fixture["integrity"]
    assert _repo_hash(fixture, canonical_media=True) == served["content_hash"]
    assert (
        _third_party_hash(fixture["interaction"], served["hashed_fields"])
        == served["content_hash"]
    )
    assert served["recomputed"] == "match"


def test_fixture_v2_still_recomputes_to_a_match() -> None:
    """A3: the superseded v2 (no ``input_media`` key at all) is the shape of every row
    written before migration 040; both recipes reproduce its hash."""
    fixture = load(FIXTURE_V2)
    assert "input_media" not in fixture["interaction"]
    served = fixture["integrity"]
    assert content_hash(fixture["interaction"]) == served["content_hash"]
    assert (
        _third_party_hash_v2(fixture["interaction"], served["hashed_fields"])
        == served["content_hash"]
    )


def _third_party_hash_v2(interaction: dict[str, Any], hashed_fields: list[str]) -> str:
    payload = {k: interaction[k] for k in hashed_fields}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def test_fixture_v3_image_object_form_digest_differs() -> None:
    """The G25' neuter is real: hashing the served object, not its stored text."""
    fixture = load(FIXTURE_V3_IMAGE)
    assert (
        _repo_hash(fixture, canonical_media=False)
        != fixture["integrity"]["content_hash"]
    )


def test_fixture_v3_hashed_fields_lists_input_media_only_when_not_null() -> None:
    assert "input_media" not in load(FIXTURE_V3)["integrity"]["hashed_fields"]
    assert "input_media" in load(FIXTURE_V3_IMAGE)["integrity"]["hashed_fields"]


def test_fixture_v4_lists_output_media_and_not_input_media() -> None:
    served = load(FIXTURE_V4)["integrity"]["hashed_fields"]
    assert "output_media" in served and "input_media" not in served


def test_hash_inputs_text_is_the_fixtures() -> None:
    """Fixture v5 freezes the served recipe text (B6 ADDENDUM-3 section 3.1). v3 / v3-image
    and v4 froze the one- and two-field predecessors: each stays a correct recipe for every
    row whose later optional fields are null (``test_the_one_field_recipe_still_reproduces_v3``,
    ``test_the_two_field_recipe_still_reproduces_v4``), so those bytes are never edited."""
    assert load(FIXTURE_V5)["integrity"]["hash_inputs"] == HASH_INPUTS


def test_hash_inputs_names_both_optional_fields() -> None:
    """Gate r3 O4, re-pinned (never deleted): the served text names EVERY optional hashed
    field (the identity pin to ``integrity._OPTIONAL_CONTENT_FIELDS``, so a fourth field that
    is not added to the text is RED) and the stored-text serialisation of each."""
    found = re.search(r"for name in (\([^)]*\))", HASH_INPUTS)
    assert found is not None
    assert tuple(ast.literal_eval(found.group(1))) == integrity._OPTIONAL_CONTENT_FIELDS
    assert "payload[name] = json.dumps(interaction[name], sort_keys=True" in HASH_INPUTS
    listed = ", ".join(f"'{n}'" for n in integrity._OPTIONAL_CONTENT_FIELDS[:-1])
    last = integrity._OPTIONAL_CONTENT_FIELDS[-1]
    assert f"hashed_fields lists {listed} and '{last}' only when" in HASH_INPUTS


@pytest.mark.parametrize("path", [FIXTURE_V3, FIXTURE_V3_IMAGE], ids=lambda p: p.name)
def test_the_one_field_recipe_still_reproduces_v3(path: Path) -> None:
    """The text served before IMAGES-AUDITED (kept in the v3 fixtures) is still correct for
    a row without ``output_media``: a third party holding an old document is not stranded."""
    fixture = load(path)
    old_text = fixture["integrity"]["hash_inputs"]
    assert "for name in" not in old_text
    interaction, served = fixture["interaction"], fixture["integrity"]
    payload = {k: interaction[k] for k in served["hashed_fields"]}
    if interaction["input_media"] is not None:
        payload["input_media"] = json.dumps(
            interaction["input_media"], sort_keys=True, separators=(",", ":")
        )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    assert hashlib.sha256(canonical.encode()).hexdigest() == served["content_hash"]


def test_the_two_field_recipe_still_reproduces_v4() -> None:
    """The text served before B6 (kept in fixture v4) is still correct for a row without
    ``web_search``: a third party holding an old document is not stranded."""
    fixture = load(FIXTURE_V4)
    old_text = fixture["integrity"]["hash_inputs"]
    assert "'web_search'" not in old_text
    interaction, served = fixture["interaction"], fixture["integrity"]
    payload = {k: interaction[k] for k in served["hashed_fields"]}
    for name in ("input_media", "output_media"):
        if interaction.get(name) is not None:
            payload[name] = json.dumps(
                interaction[name], sort_keys=True, separators=(",", ":")
            )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    assert hashlib.sha256(canonical.encode()).hexdigest() == served["content_hash"]
