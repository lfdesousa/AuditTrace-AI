"""Bruno requests for the corpus publish contract (SPEC webui corpus curator, WU-C4).

The three ``memory/corpus`` requests drive ``POST /memory/index`` for one stored
document: private, published (``promote=corpus``) and refused without the corpus
scope. They are parameterised (the key is an env var with no default), carry no
credential, and assert the exact status and the tier of the answer.
"""

from __future__ import annotations

from pathlib import Path

from tests._bruno_blocks import _block

CORPUS_DIR = Path(__file__).resolve().parent.parent / "bruno/audittrace/memory/corpus"
URLS = {
    "01-index-private.bru": "url: {{baseUrl}}/memory/index?file={{publishFileKey}}",
    "02-publish.bru": (
        "url: {{baseUrl}}/memory/index?file={{publishFileKey}}&promote=corpus"
    ),
    "03-publish-refused.bru": (
        "url: {{baseUrl}}/memory/index?file={{publishFileKey}}&promote=corpus"
    ),
}


def _text(name: str) -> str:
    return (CORPUS_DIR / name).read_text(encoding="utf-8")


def test_the_three_requests_exist_and_use_the_index_route() -> None:
    assert sorted(p.name for p in CORPUS_DIR.glob("*.bru")) == sorted(URLS)
    for name, url in URLS.items():
        lines = [line.strip() for line in _text(name).splitlines()]
        assert url in lines, f"{name}: url line differs"
        assert "auth: bearer" in lines
        assert "token: {{accessToken}}" in lines


def test_no_request_carries_a_credential_or_a_default_key() -> None:
    for name in URLS:
        text = _text(name)
        assert "eyJ" not in text, f"{name}: a JWT-shaped value"
        assert "Bearer " not in text
        assert "publishFileKey:" not in text, "the key must be passed, not defaulted"


def test_publish_asserts_the_corpus_tier_and_refusal_the_exact_403() -> None:
    publish = _block(_text("02-publish.bru"), "tests")
    assert 'expect(body.tier).to.equal("corpus");' in publish
    assert "expect(res.getStatus()).to.equal(200);" in publish
    private = _block(_text("01-index-private.bru"), "tests")
    assert 'expect(body.tier).to.equal("private");' in private
    refused = _block(_text("03-publish-refused.bru"), "tests")
    assert "expect(res.getStatus()).to.equal(403);" in refused
    assert "memory:corpus:[a-z_]+:write" in refused
    assert "expect(body.tier).to.equal(undefined);" in refused
