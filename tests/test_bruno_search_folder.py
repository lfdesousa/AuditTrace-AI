"""B6 WU-L part 1: the shipped Bruno ``search/`` folder cannot drift from the routes.

The rc1 live check runs ``bru run search --env cluster`` through the public API (never a
throwaway ``.bru``). This file pins, per request, the method, the exact route, the token
slot (the scope it needs), the exact status asserted and the stashed variables, and that
every environment file defaults the inputs.

Neuters (each alone turns a cell RED): delete a request -> the folder-set cell; point 01 at
another route or method -> the route cell; swap 02's token slot for ``{{accessToken}}`` ->
the token cell (the refusal would be run with the scoped token); change an asserted exact
status to ``oneOf`` -> the status cell; drop a default from one environment file -> that
env's cell.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests._bruno_blocks import _block, _code_lines

COLLECTION = Path(__file__).resolve().parent.parent / "bruno" / "audittrace"
SEARCH = COLLECTION / "search"
ENVS = ("cluster", "cluster-session-e2e", "local")
ENV_VARS = (
    "searchQuery",
    "searchMaxResults",
    "searchFetchPages",
    "searchPolicyHosts",
    "searchInteractionId",
)

#: name -> (seq, method, url, token slot, required scope named in docs)
REQUESTS = {
    "01-search.bru": (
        1,
        "post",
        "{{baseUrl}}/v1/web/search",
        "accessToken",
        "web_search",
    ),
    "02-search-refused-no-scope.bru": (
        2,
        "post",
        "{{baseUrl}}/v1/web/search",
        "tokenUserA",
        "web_search",
    ),
    "03-read-policy-put.bru": (
        3,
        "put",
        "{{baseUrl}}/system/web-search/read-policy",
        "accessToken",
        "audittrace:admin",
    ),
    "04-read-policy-invalid.bru": (
        4,
        "put",
        "{{baseUrl}}/system/web-search/read-policy",
        "accessToken",
        "audittrace:admin",
    ),
    "05-interaction-readback.bru": (
        5,
        "get",
        "{{baseUrl}}/evidence/interactions/{{searchInteractionId}}",
        "accessToken",
        "audittrace:audit",
    ),
}

#: name -> the exact status its tests pin (a `oneOf` or a range would not do)
STATUS = {
    "01-search.bru": 200,
    "02-search-refused-no-scope.bru": 403,
    "03-read-policy-put.bru": 200,
    "04-read-policy-invalid.bru": 400,
    "05-interaction-readback.bru": 200,
}


def _text(name: str) -> str:
    return (SEARCH / name).read_text()


def test_folder_holds_exactly_the_five_requests_and_no_throwaway() -> None:
    found = sorted(p.name for p in SEARCH.iterdir())
    assert found == sorted(REQUESTS)
    assert not [n for n in found if n.startswith("_tmp")]


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_each_request_has_its_seq_method_route_and_token_slot(name: str) -> None:
    seq, method, url, slot, _scope = REQUESTS[name]
    text = _text(name)
    assert re.search(rf"^  seq: {seq}$", _block(text, "meta"), re.M)
    assert _block(text, method).splitlines()[0].strip() == f"url: {url}"
    assert "auth: bearer" in _block(text, method)
    assert _block(text, "auth:bearer").strip() == f"token: {{{{{slot}}}}}"


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_each_request_names_the_scope_it_needs(name: str) -> None:
    assert REQUESTS[name][4] in _block(_text(name), "docs")


@pytest.mark.parametrize("name", sorted(STATUS))
def test_each_request_asserts_its_exact_status(name: str) -> None:
    lines = _code_lines(SEARCH / name)
    assert f"expect(res.getStatus()).to.equal({STATUS[name]});" in lines
    assert not [ln for ln in lines if "getStatus()" in ln and "oneOf" in ln]


def test_the_refusal_pins_the_exact_body_and_never_uses_the_scoped_token() -> None:
    lines = _code_lines(SEARCH / "02-search-refused-no-scope.bru")
    assert (
        'expect(res.getBody()).to.deep.equal({ detail: "Required scope: '
        'audittrace:web_search" });'
    ) in lines
    assert (
        "{{accessToken}}"
        not in _text("02-search-refused-no-scope.bru").split("docs {")[0]
    )


def test_the_invalid_policy_pins_the_error_code() -> None:
    lines = _code_lines(SEARCH / "04-read-policy-invalid.bru")
    assert 'expect(body.error.code).to.equal("web_search_policy_invalid");' in lines


def test_the_search_stashes_the_row_id_the_readback_consumes() -> None:
    search = _text("01-search.bru")
    assert 'bru.setVar("searchInteractionId", String(body.interaction_id));' in search
    assert 'bru.setVar("searchTraceId", body.trace_id);' in search
    readback = _text("05-interaction-readback.bru")
    assert (
        'bru.getVar("searchInteractionId") || bru.getEnvVar("searchInteractionId")'
        in readback
    )
    assert 'expect(body.interaction.event_class).to.equal("web_search");' in readback
    assert 'expect(res.getBody().integrity.recomputed).to.equal("match");' in readback


def test_the_fetched_page_hash_rule_and_contract_are_pinned() -> None:
    lines = _code_lines(SEARCH / "01-search.bru")
    assert 'expect(body.contract).to.equal("audittrace.web_search.v1");' in lines
    assert 'if (p.fetch === "fetched") {' in lines
    assert "expect(p.sha256).to.match(/^[0-9a-f]{64}$/);" in lines


def test_the_policy_put_builds_its_document_from_the_env_list() -> None:
    lines = _code_lines(SEARCH / "03-read-policy-put.bru", "script:pre-request")
    assert "req.setBody({ schema: 1, read_pages: true, hosts: hosts });" in lines
    assert 'bru.getEnvVar("searchPolicyHosts")' in " ".join(lines)


@pytest.mark.parametrize("env", ENVS)
@pytest.mark.parametrize("var", ENV_VARS)
def test_every_environment_defaults_the_variables(env: str, var: str) -> None:
    text = (COLLECTION / "environments" / f"{env}.bru").read_text()
    vars_block = text.split("vars:secret", 1)[0]
    assert re.search(rf"^  {var}: \S", vars_block, re.M)


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_no_request_carries_a_literal_token(name: str) -> None:
    assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}", _text(name))
