"""IMAGES-AUDITED AC-B2, AC-C7a-c (ADDENDUM-2 section 8) -- the evidence document lists
EVERY row of a message, bounded, owner-scoped, each with its own integrity verdict.

A console message that triggers an image tool has three rows under one
``client_message_id`` (the chat turn that calls the tool, the image row, the final chat
turn). Before this change the document served only the newest. AC-C7d (the BFF relays the
document byte-for-byte) is ``tests/bff/test_images_route.py``.

Neuters (each alone): drop the ordering -> ``test_three_rows_..._ascending`` RED; keep
``.limit(1)`` -> same RED; remove the bound (``EVIDENCE_ROWS_MAX``) -> ``test_51_rows_...``
RED; reuse the newest row's integrity block for every element -> ``test_one_tampered_..``
RED; drop the owner filter -> ``test_another_users_row_...`` RED.
"""

from __future__ import annotations

from typing import Any

import pytest

from audittrace.routes.chat import _persist_interaction
from audittrace.services.evidence.compose import EVIDENCE_ROWS_MAX
from tests._evidence_rig import (
    AUDIT_SCOPE,
    FIXTURE_V3,
    get,
    load,
    row_from_fixture,
    seed,
)
from tests._images_rig import (
    JPEG,
    OTHER,
    USER,
    FakeUpstream,
    good_request,
    image_body,
    images_env,
    ok,
    post_images,
    sha256,
)

V3 = load(FIXTURE_V3)
FIXTURE_USER = V3["interaction"]["user_id"]
MID = V3["interaction"]["client_message_id"]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Any:
    with FakeUpstream() as fake, images_env(monkeypatch, images_url=fake.base_url):
        fake.respond = lambda _i: ok(image_body(JPEG))
        yield fake


async def test_three_rows_of_one_message_are_served_ascending_image_in_the_middle(
    client: Any, served: FakeUpstream
) -> None:
    for answer in ("tool call turn",):
        await _persist_interaction(
            "p", "s", "q", answer, 1, 1, "sess", "m", USER, client_message_id="m-1"
        )
    assert (
        post_images(
            client, good_request(), headers={"X-AuditTrace-Message-Id": "m-1"}
        ).status_code
        == 200
    )
    await _persist_interaction(
        "p", "s", "q", "final turn", 1, 1, "sess", "m", USER, client_message_id="m-1"
    )
    document = get(client, "/evidence/messages/m-1", USER, AUDIT_SCOPE).json()
    rows = document["rows"]
    ids = [r["interaction"]["id"] for r in rows]
    assert ids == sorted(ids) and len(ids) == 3
    assert [r["interaction"]["event_class"] for r in rows] == [None, "image_gen", None]
    image = rows[1]
    assert image["interaction"]["output_media"]["images"][0]["sha256"] == sha256(JPEG)
    assert image["integrity"]["recomputed"] == "match"
    assert [r["integrity"]["recomputed"] for r in rows] == ["match"] * 3
    # the top level stays the newest row (compatibility) and equals the last element
    assert document["interaction"]["id"] == ids[-1]
    assert rows[-1]["interaction"] == document["interaction"]
    assert rows[-1]["integrity"] == document["integrity"]
    assert document["lookup"]["candidates"] == 3 and document["rows_truncated"] is False


async def test_by_interaction_id_serves_that_one_row(
    client: Any, served: FakeUpstream
) -> None:
    await seed(row_from_fixture(V3, id=5), row_from_fixture(V3, id=6))
    document = get(client, "/evidence/interactions/5", FIXTURE_USER, AUDIT_SCOPE).json()
    assert [r["interaction"]["id"] for r in document["rows"]] == [5]
    assert document["rows_truncated"] is False


async def test_51_rows_serve_the_newest_50_and_say_so(client: Any) -> None:
    assert EVIDENCE_ROWS_MAX == 50
    await seed(*(row_from_fixture(V3, id=i) for i in range(1, 52)))
    document = get(client, f"/evidence/messages/{MID}", FIXTURE_USER).json()
    ids = [r["interaction"]["id"] for r in document["rows"]]
    assert ids == list(range(2, 52))  # the oldest (1) is absent, ascending
    assert document["rows_truncated"] is True
    assert document["lookup"]["candidates"] == 51
    assert document["interaction"]["id"] == 51


async def test_50_rows_are_not_truncated(client: Any) -> None:
    await seed(*(row_from_fixture(V3, id=i) for i in range(1, 51)))
    document = get(client, f"/evidence/messages/{MID}", FIXTURE_USER).json()
    assert len(document["rows"]) == 50
    assert document["rows_truncated"] is False
    assert document["lookup"]["candidates"] == 50


async def test_another_users_row_is_in_neither_rows_nor_candidates(
    client: Any,
) -> None:
    await seed(
        row_from_fixture(V3, id=1),
        row_from_fixture(V3, id=2, user_id=OTHER),
    )
    mine = get(client, f"/evidence/messages/{MID}", FIXTURE_USER).json()
    assert [r["interaction"]["id"] for r in mine["rows"]] == [1]
    assert mine["lookup"]["candidates"] == 1
    assert OTHER not in str(mine)
    # a user who owns none gets the 404 of an unknown message
    nothing = get(
        client, f"/evidence/messages/{MID}", "00000000-0000-4000-8000-0000000000cc"
    )
    assert nothing.status_code == 404
    unknown = get(client, "/evidence/messages/no-such-message", FIXTURE_USER)
    assert (nothing.status_code, nothing.text) == (unknown.status_code, unknown.text)


async def test_one_tampered_row_is_a_mismatch_and_the_others_still_match(
    client: Any,
) -> None:
    await seed(
        row_from_fixture(V3, id=1),
        row_from_fixture(V3, id=2, answer="altered after the hash was taken"),
        row_from_fixture(V3, id=3),
    )
    document = get(client, f"/evidence/messages/{MID}", FIXTURE_USER).json()
    verdicts = {
        r["interaction"]["id"]: r["integrity"]["recomputed"] for r in document["rows"]
    }
    assert verdicts == {1: "match", 2: "mismatch", 3: "match"}
