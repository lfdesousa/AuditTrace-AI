"""Bruno collection attribution (GRAFANA-RECALL-PANELS WU-2, ADDENDUM-1).

One conditional pre-request site attributes every request (X-Agent-Role / X-Source) when
the env vars are set; no request file carries an attribution placeholder; the post-write
read-back (03d) is the literal verification read and the token probe is the shipped
session listing (neither is a recall).
"""

from __future__ import annotations

from pathlib import Path

from tests._bruno_blocks import _block, _code_lines

COLLECTION_DIR = Path(__file__).resolve().parent.parent / "bruno/audittrace"
COLLECTION = COLLECTION_DIR / "collection.bru"
EXPECTED = [
    "const attribute = (envName, header) => {",
    "const v = bru.getEnvVar(envName);",
    "if (v) {",
    "req.setHeader(header, v);",
    "}",
    "};",
    'attribute("agentRole", "X-Agent-Role");',
    'attribute("agentSource", "X-Source");',
]
READ_BACK = COLLECTION_DIR / "memory/semantic/03d-read-back-after-write.bru"
READ_BACK_URL = (
    "url: {{baseUrl}}/memory/semantic/{{exampleCollection}}/{{exampleDocId}}"
    "?whole_document=true&write_verification=true"
)
PROBE = COLLECTION_DIR / "memory/conversational/01-list-sessions.bru"
PLACEHOLDERS = ("{{agentRole}}", "{{agentSource}}")


def test_collection_script_sets_attribution_headers_only_when_given() -> None:
    lines = _code_lines(COLLECTION, "script:pre-request")
    assert lines[-len(EXPECTED) :] == EXPECTED


def test_no_request_file_carries_an_attribution_placeholder() -> None:
    offenders = sorted(
        str(path.relative_to(COLLECTION_DIR))
        for path in COLLECTION_DIR.rglob("*.bru")
        if any(token in path.read_text() for token in PLACEHOLDERS)
    )
    assert offenders == []


def test_the_read_back_request_is_the_literal_verification_read() -> None:
    assert READ_BACK.is_file()
    assert [ln for ln in _code_lines(READ_BACK, "get") if ln.startswith("url:")] == [
        READ_BACK_URL
    ]
    assert _code_lines(READ_BACK, "query") == [
        "whole_document: true",
        "write_verification: true",
    ]
    assert _block(READ_BACK.read_text(), "headers") == ""


def test_the_probe_request_is_the_shipped_session_listing() -> None:
    assert [ln for ln in _code_lines(PROBE, "get") if ln.startswith("url:")] == [
        "url: {{baseUrl}}/memory/conversational?limit=20"
    ]
    assert _block(PROBE.read_text(), "headers") == ""
