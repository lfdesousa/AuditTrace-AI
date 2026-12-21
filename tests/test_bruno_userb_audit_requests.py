"""Second-user own-row reads (decision 2026-12-20): ``identities/18`` and ``19`` send
``{{tokenUserB}}``; ``audit/01`` sends the operator's ``{{accessToken}}``. Each asserts
that EVERY returned row's ``user_id`` equals the ``sub`` decoded from the token it
actually sent, so an audit list that silently ran as the wrong identity is red.

Neuters (each alone turns a cell RED): swap a request's bearer slot -> the token cell;
decode a different slot than the one sent -> the decode cell; drop the per-row ``user_id``
loop -> the loop cell; drop the "at least one row" assertion from 18 -> that cell; change
a URL -> the URL cell; widen the status to ``oneOf`` -> the status cell; remove
``--env-key tokenUserB`` or the reason from a docs block -> the docs cell; add a literal
token -> the token-literal cell.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests._bruno_blocks import _block, _code_lines

COLLECTION = Path(__file__).resolve().parent.parent / "bruno" / "audittrace"

#: path under bruno/audittrace -> (url, token slot, response array key)
REQUESTS = {
    "identities/18-userb-audit-list.bru": (
        "{{baseUrl}}/interactions?limit={{auditLimit}}&since={{auditSince}}",
        "tokenUserB",
        "interactions",
    ),
    "identities/19-userb-conversational-list.bru": (
        "{{baseUrl}}/memory/conversational?limit=20",
        "tokenUserB",
        "items",
    ),
    "audit/01-list-interactions.bru": (
        "{{baseUrl}}/interactions?limit={{auditLimit}}&since={{auditSince}}",
        "accessToken",
        "interactions",
    ),
}
USER_B = sorted(p for p in REQUESTS if p.startswith("identities/"))


def _text(rel: str) -> str:
    return (COLLECTION / rel).read_text()


def _decode_lines(slot: str) -> list[str]:
    return [
        f'const tok = bru.getEnvVar("{slot}");',
        'const parts = tok.split(".");',
        'const pad = (s) => s + "=".repeat((4 - s.length % 4) % 4);',
        'const claims = JSON.parse(atob(pad(parts[1].replace(/-/g, "+").replace(/_/g, "/"))));',
        "const mySub = claims.sub;",
    ]


@pytest.mark.parametrize("rel", sorted(REQUESTS))
def test_url_token_slot_and_exact_status(rel: str) -> None:
    url, slot, _ = REQUESTS[rel]
    text = _text(rel)
    assert f"  url: {url}\n" in text
    assert _block(text, "auth:bearer").strip() == f"token: {{{{{slot}}}}}"
    lines = _code_lines(COLLECTION / rel)
    assert lines.count("expect(res.getStatus()).to.equal(200);") == 1
    assert not [ln for ln in lines if "getStatus()" in ln and "oneOf" in ln]


@pytest.mark.parametrize("rel", sorted(REQUESTS))
def test_every_row_is_the_sub_of_the_token_that_was_sent(rel: str) -> None:
    _, slot, key = REQUESTS[rel]
    lines = _code_lines(COLLECTION / rel)
    for expected in _decode_lines(slot):
        assert lines.count(expected) == 1, expected
    # the sub is compared on EVERY row, as code, inside a loop over the response array
    assert f"const rows = res.getBody().{key};" in lines
    loop = lines.index("for (const row of rows) {")
    assert lines[loop + 1] == "expect(row.user_id).to.equal(mySub);"
    assert lines[loop + 2] == "}"
    # the decoded sub must not be an empty string (a token with no sub proves nothing)
    assert 'expect(mySub).to.be.a("string").and.not.equal("");' in lines


@pytest.mark.parametrize("rel", sorted(REQUESTS))
def test_decode_reads_no_other_slot_than_the_one_sent(rel: str) -> None:
    _, slot, _ = REQUESTS[rel]
    others = {"accessToken", "tokenUserA", "tokenUserB"} - {slot}
    code = "\n".join(_code_lines(COLLECTION / rel))
    for other in others:
        assert f'getEnvVar("{other}")' not in code


def test_the_audit_list_requires_at_least_one_row() -> None:
    lines = _code_lines(COLLECTION / "identities/18-userb-audit-list.bru")
    assert "expect(rows.length).to.be.greaterThan(0);" in lines
    assert lines.index("expect(rows.length).to.be.greaterThan(0);") < lines.index(
        "for (const row of rows) {"
    )


@pytest.mark.parametrize("rel", USER_B)
def test_docs_name_the_dedicated_slot_login_and_the_reason(rel: str) -> None:
    docs = _block(_text(rel), "docs")
    flat = " ".join(docs.split())
    assert "scripts/audittrace-login --env-key tokenUserB" in flat
    assert "default accessToken stays the operator" in flat
    assert "silently ran as the wrong identity" in flat


def test_the_audit_list_docs_say_the_second_user_must_have_written_rows_first() -> None:
    flat = " ".join(_block(_text("identities/18-userb-audit-list.bru"), "docs").split())
    assert "has written rows before this runs" in flat


@pytest.mark.parametrize("rel", sorted(REQUESTS))
def test_no_request_carries_a_literal_token(rel: str) -> None:
    assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}", _text(rel))


@pytest.mark.parametrize("rel", USER_B)
def test_user_b_requests_are_numbered_clear_of_the_operator_files(rel: str) -> None:
    # 15, 16 and 17 belong to untracked operator files; these take 18 and 19
    assert Path(rel).name[:2] in {"18", "19"}
