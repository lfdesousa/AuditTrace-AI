"""B6 WU-L part 1: the shipped Bruno ``search/`` folder cannot drift from the routes.

The rc1 live check runs ``bru run search --env cluster`` through the public API (never a
throwaway ``.bru``). This file pins, per request, the method, the exact route, the token
slot (the scope it needs), the exact status asserted and the stashed variables, and that
every environment file defaults the inputs.

The method, the path and the scope of every request are DERIVED from the app
(``create_app().openapi()``: path, method, ``security`` scopes), and the contract names the
requests assert are IMPORTED from the code (``CONTRACT``, ``INVALID``, the evidence
``CONTRACT``), so a change in the code turns this file RED instead of leaving a stale
collection green.

Neuters (each alone turns a cell RED): rename a route in the code -> the route cell; change a
route's required scope in the code -> the scope cells; change a CONTRACT or ``INVALID``
constant in the code -> the contract cells; delete a request -> the folder-set cell; swap
02's token slot for ``{{accessToken}}`` -> the token cell; change an asserted exact status
to ``oneOf`` -> the status cell; drop a default from one environment file, or make the
default policy ``*`` -> that env's cell; delete 06 -> the folder-set cell; change 07's
status to ``oneOf`` -> its status cell; drop ``searchPolicyEngines`` from one environment ->
that env's cell; rename a route scope to a prefix of itself (``audittrace:audit`` to
``audittrace:aud``) -> the scope cells (whole-token match, reviewer advisory B1).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from audittrace.routes.web_search import CONTRACT as SEARCH_CONTRACT
from audittrace.routes.web_search_policy import ENGINE_NOT_SUPPORTED, INVALID
from audittrace.server import create_app
from audittrace.services.evidence.compose import CONTRACT as EVIDENCE_CONTRACT
from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.request_validation import parse_request
from tests._bruno_blocks import _block, _code_lines

COLLECTION = Path(__file__).resolve().parent.parent / "bruno" / "audittrace"
SEARCH = COLLECTION / "search"
ENVS = ("cluster", "cluster-session-e2e", "local")
ENV_VARS = (
    "searchQuery",
    "searchMaxResults",
    "searchFetchPages",
    "searchPolicyHosts",
    "searchPolicyEngines",
    "searchInteractionId",
)

#: name -> (seq, method, token slot); the path and the scope are read from the app
REQUESTS = {
    "01-search.bru": (1, "post", "accessToken"),
    "02-search-refused-no-scope.bru": (2, "post", "tokenUserA"),
    "03-read-policy-put.bru": (3, "put", "accessToken"),
    "04-read-policy-invalid.bru": (4, "put", "accessToken"),
    "05-interaction-readback.bru": (5, "get", "accessToken"),
    "06-read-policy-engines.bru": (6, "put", "accessToken"),
    "07-read-policy-engine-outside.bru": (7, "put", "accessToken"),
}

DEFAULT_POLICY_HOSTS = "en.wikipedia.org,fr.wikipedia.org"

#: name -> the exact status its tests pin (a `oneOf` or a range would not do)
STATUS = {
    "01-search.bru": 200,
    "02-search-refused-no-scope.bru": 403,
    "03-read-policy-put.bru": 200,
    "04-read-policy-invalid.bru": 400,
    "05-interaction-readback.bru": 200,
    "06-read-policy-engines.bru": 200,
    "07-read-policy-engine-outside.bru": 400,
}


def _text(name: str) -> str:
    return (SEARCH / name).read_text()


def _shape(path: str) -> str:
    """Normalise a ``{{var}}`` or ``{param}`` path segment so a .bru and a route compare."""
    return re.sub(r"\{\{[^}]+\}\}|\{[^}]+\}", "{}", path)


@pytest.fixture(scope="module")
def openapi() -> dict[str, Any]:
    return create_app().openapi()


def _url(name: str) -> str:
    method = REQUESTS[name][1]
    first = _block(_text(name), method).splitlines()[0].strip()
    assert first.startswith("url: {{baseUrl}}")
    return first.removeprefix("url: {{baseUrl}}")


def _operation(openapi: dict[str, Any], name: str) -> dict[str, Any]:
    """The app's operation for a request: the route must exist under that method and path."""
    method, shape = REQUESTS[name][1], _shape(_url(name))
    found = [
        ops[method]
        for path, ops in openapi["paths"].items()
        if _shape(path) == shape and method in ops
    ]
    assert len(found) == 1, f"{name}: no route {method.upper()} {_url(name)} in the app"
    return found[0]


def _scope(openapi: dict[str, Any], name: str) -> str:
    required = [
        s for req in _operation(openapi, name)["security"] for s in req.values()
    ]
    assert len(required) == 1 and len(required[0]) == 1, f"{name}: one scope expected"
    return str(required[0][0])


def test_folder_holds_exactly_the_seven_requests_and_no_throwaway() -> None:
    found = sorted(p.name for p in SEARCH.iterdir())
    assert found == sorted(REQUESTS)
    assert not [n for n in found if n.startswith("_tmp")]


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_each_request_has_its_seq_method_and_token_slot(name: str) -> None:
    seq, method, slot = REQUESTS[name]
    text = _text(name)
    assert re.search(rf"^  seq: {seq}$", _block(text, "meta"), re.M)
    assert "auth: bearer" in _block(text, method)
    assert _block(text, "auth:bearer").strip() == f"token: {{{{{slot}}}}}"


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_each_request_hits_a_route_that_exists_in_the_app(
    name: str, openapi: dict[str, Any]
) -> None:
    assert _operation(openapi, name)


def test_the_requests_that_share_a_route_share_the_app_operation(
    openapi: dict[str, Any],
) -> None:
    assert _url("01-search.bru") == _url("02-search-refused-no-scope.bru")
    for name in (
        "04-read-policy-invalid.bru",
        "06-read-policy-engines.bru",
        "07-read-policy-engine-outside.bru",
    ):
        assert _url("03-read-policy-put.bru") == _url(name)
    assert _operation(openapi, "01-search.bru")["operationId"]


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_each_request_names_the_scope_the_app_requires(
    name: str, openapi: dict[str, Any]
) -> None:
    scope = _scope(openapi, name)
    # a whole token: not preceded or followed by a letter, digit, ':', '_' or '-', so a
    # route scope renamed to a prefix of itself (audittrace:audit -> audittrace:aud) is red
    token = rf"(?<![A-Za-z0-9:_-]){re.escape(scope)}(?![A-Za-z0-9:_-])"
    assert re.search(token, _block(_text(name), "docs")), f"{name}: scope {scope}"


@pytest.mark.parametrize("name", sorted(STATUS))
def test_each_request_asserts_its_exact_status(name: str) -> None:
    lines = _code_lines(SEARCH / name)
    assert f"expect(res.getStatus()).to.equal({STATUS[name]});" in lines
    assert not [ln for ln in lines if "getStatus()" in ln and "oneOf" in ln]


def test_the_refusal_pins_the_exact_body_and_never_uses_the_scoped_token(
    openapi: dict[str, Any],
) -> None:
    lines = _code_lines(SEARCH / "02-search-refused-no-scope.bru")
    scope = _scope(openapi, "02-search-refused-no-scope.bru")
    assert (
        f'expect(res.getBody()).to.deep.equal({{ detail: "Required scope: {scope}" }});'
    ) in lines
    assert (
        "{{accessToken}}"
        not in _text("02-search-refused-no-scope.bru").split("docs {")[0]
    )


def test_the_invalid_policy_pins_the_error_code() -> None:
    lines = _code_lines(SEARCH / "04-read-policy-invalid.bru")
    assert f'expect(body.error.code).to.equal("{INVALID}");' in lines
    assert "expect(body.error.status).to.equal(400);" in lines


def test_the_engine_refusal_pins_the_exact_code_and_param() -> None:
    lines = _code_lines(SEARCH / "07-read-policy-engine-outside.bru")
    assert f'expect(body.error.code).to.equal("{ENGINE_NOT_SUPPORTED}");' in lines
    assert 'expect(body.error.param).to.equal("engines");' in lines
    assert 'expect(body.error.type).to.equal("invalid_request_error");' in lines
    assert "expect(body.error.status).to.equal(400);" in lines
    assert '"engines": ["audittrace-no-such-engine"]' in _block(
        _text("07-read-policy-engine-outside.bru"), "body:json"
    )


def test_the_engine_selection_put_builds_its_document_from_the_env_lists() -> None:
    lines = _code_lines(SEARCH / "06-read-policy-engines.bru", "script:pre-request")
    assert (
        "req.setBody({ schema: 1, read_pages: true, hosts: hosts, engines: engines });"
        in lines
    )
    assert 'const engines = split("searchPolicyEngines");' in lines


def test_the_search_stashes_the_row_id_the_readback_consumes() -> None:
    search = _text("01-search.bru")
    assert 'bru.setVar("searchInteractionId", String(body.interaction_id));' in search
    assert 'bru.setVar("searchTraceId", body.trace_id);' in search
    readback = _text("05-interaction-readback.bru")
    assert (
        'bru.getVar("searchInteractionId") || bru.getEnvVar("searchInteractionId")'
        in readback
    )
    assert f'expect(body.contract).to.equal("{EVIDENCE_CONTRACT}");' in _code_lines(
        SEARCH / "05-interaction-readback.bru"
    )
    assert 'expect(body.interaction.event_class).to.equal("web_search");' in readback
    assert 'expect(res.getBody().integrity.recomputed).to.equal("match");' in readback


def test_the_fetched_page_hash_rule_and_contract_are_pinned() -> None:
    lines = _code_lines(SEARCH / "01-search.bru")
    assert f'expect(body.contract).to.equal("{SEARCH_CONTRACT}");' in lines
    assert 'if (p.fetch === "fetched") {' in lines
    assert "expect(p.sha256).to.match(/^[0-9a-f]{64}$/);" in lines


def test_the_policy_put_builds_its_document_from_the_env_list() -> None:
    lines = _code_lines(SEARCH / "03-read-policy-put.bru", "script:pre-request")
    assert "req.setBody({ schema: 1, read_pages: true, hosts: hosts });" in lines
    assert 'bru.getEnvVar("searchPolicyHosts")' in " ".join(lines)


def test_the_policy_request_asserts_the_outcome_matching_the_list_it_sent() -> None:
    text = _text("03-read-policy-put.bru")
    assert 'hosts.indexOf("*") >= 0 ? "all" : "listed"' in text
    assert (
        'expect(body.outcome).to.equal(bru.getVar("searchPolicyExpectedOutcome"));'
        in _code_lines(SEARCH / "03-read-policy-put.bru")
    )


@pytest.mark.parametrize("env", ENVS)
def test_the_default_read_policy_is_a_listed_set_never_the_whole_web(env: str) -> None:
    """``*`` is an explicit opt-in (``--env-var searchPolicyHosts=*``), never the default."""
    text = (COLLECTION / "environments" / f"{env}.bru").read_text()
    m = re.search(r"^  searchPolicyHosts: (\S+)$", text.split("vars:secret")[0], re.M)
    assert m
    assert m.group(1) == DEFAULT_POLICY_HOSTS
    assert "*" not in m.group(1).split(",")


def test_the_readme_documents_the_listed_default_and_the_star_opt_in() -> None:
    row = next(
        ln
        for ln in (COLLECTION / "README.md").read_text().splitlines()
        if "search/01..07" in ln
    )
    assert DEFAULT_POLICY_HOSTS in row
    assert "searchPolicyHosts=*" in row
    assert "searchPolicyEngines" in row and "web_search_engine_not_supported" in row


@pytest.mark.parametrize("env", ENVS)
@pytest.mark.parametrize("var", ENV_VARS)
def test_every_environment_defaults_the_variables(env: str, var: str) -> None:
    text = (COLLECTION / "environments" / f"{env}.bru").read_text()
    vars_block = text.split("vars:secret", 1)[0]
    assert re.search(rf"^  {var}: \S", vars_block, re.M)


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_no_request_carries_a_literal_token(name: str) -> None:
    assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}", _text(name))


# ---- the optional ``language`` field (decision 2026-12-20) -----------------------------
#
# Neuters (each alone turns a cell RED): send ``language`` unconditionally (drop the ``if``)
# -> the guard cell; put ``language`` in the static ``body:json`` -> the default-body cell;
# read another env var name -> the name cell; default ``searchLanguage`` to a value in an
# environment file -> that env's cell; change the accepted pattern in the code so a
# documented value is refused -> the docs-values cell; drop the accepted-values sentence
# from the docs -> the docs cell.

LANGUAGE_GUARD = [
    'const language = bru.getEnvVar("searchLanguage");',
    "if (language) {",
    "body.language = language;",
    "}",
    "req.setBody(body);",
]


def test_the_search_sends_language_only_when_the_env_var_is_set_and_non_empty() -> None:
    lines = _code_lines(SEARCH / "01-search.bru", "script:pre-request")
    start = lines.index(LANGUAGE_GUARD[0])
    assert lines[start : start + len(LANGUAGE_GUARD)] == LANGUAGE_GUARD
    # the three always-present fields are built before the guard, in one object
    assert lines[0] == "const body = {"
    assert lines.count("body.language = language;") == 1


def test_the_default_request_body_never_names_language() -> None:
    text = _text("01-search.bru")
    assert "language" not in _block(text, "body:json")
    first = _code_lines(SEARCH / "01-search.bru", "script:pre-request")[:5]
    assert not [ln for ln in first if "language" in ln and "body.language" not in ln]


@pytest.mark.parametrize("env", ENVS)
def test_no_environment_defaults_a_search_language(env: str) -> None:
    """Unset (or empty) means omit: the default request stays byte-compatible."""
    text = (COLLECTION / "environments" / f"{env}.bru").read_text()
    vars_block = text.split("vars:secret", 1)[0]
    assert not re.search(r"^  searchLanguage: \S", vars_block, re.M)


def test_the_docs_name_the_variable_and_every_documented_value_is_accepted() -> None:
    docs = " ".join(_block(_text("01-search.bru"), "docs").split())
    assert "searchLanguage" in docs
    assert "--env-var searchLanguage=fr" in docs
    assert "fr-CH" in docs
    for value in ("fr", "en", "fr-CH"):
        assert parse_request({"query": "q", "language": value}).language == value
    for bad in ("FR", "fra", "fr_CH", "fr-ch"):
        with pytest.raises(WebSearchError) as err:
            parse_request({"query": "q", "language": bad})
        assert err.value.param == "language"
    assert "answers 400 with the param `language`" in docs
