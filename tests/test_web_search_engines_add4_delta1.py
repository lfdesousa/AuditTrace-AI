"""B6 WEB-SEARCH-AUDITED ADDENDUM-4 delta-1 -- the gate's conditions S1 to S5, A2, A3.

* S1 a query WORD is what Python ``str.split()`` yields (the pinned SearXNG splits on
  ``\\s+``): a ``!`` word behind a tab, a newline, U+00A0, U+3000, U+2028 or U+001F is
  refused like one behind a space. Neuter G1 (split on ``" "`` only) reddens these cases.
* S2 the served reading rule reads a failed ``policy_change`` row by its ``failure_class``.
* S3 the failed row of a refused ``!`` query KEEPS the query text: the query was storable.
  Neuter: keep the text only when ``error.param != "query"``.
* S4 a reported-engine key that is present in any shape other than the measured one is a
  502. Neuter: skip what is not understood.
* A2 without a ceiling a ``!`` word is sent as before (control, GREEN at base).
* A3 / S5 a ``stale`` policy fails closed; a valid snapshot is served through a store outage
  until ``MAX_STALE_S``.
"""

from __future__ import annotations

import importlib
import json
import re
import sys
from typing import Any

import pytest

from tests._evidence_rig import all_rows
from tests._web_search_rig import post_search, results, world
from tests.test_web_search_engines_add4 import (
    CEILING_ENV,
    COMMAND,
    UNRESOLVED,
    provider_requests,
    spent,
    stored,
)

WHITESPACE = {
    "tab": "\t",
    "newline": "\n",
    "no-break-space": "\u00a0",
    "ideographic-space": "\u3000",
    "line-separator": "\u2028",
    "unit-separator": "\x1f",
}
RULE = (
    "A failed row of the same kind is read by its ``failure_class``: "
    "``web_search_engine_not_supported`` says the document was refused before anything was "
    "stored; ``web_search_policy_not_recorded`` and ``web_search_policy_store_failed`` say "
    "the request was not recorded or the store did not confirm it."
)
SUPERSEDED = "``requested.sha256`` says the request was not recorded"
WHITE = re.compile(r"\s")
SHAPE_DETAIL = "the provider reports its engines in a shape this service does not know"


def flat(text: str) -> str:
    return " ".join(text.split())


def shaped(web: Any, **change: Any) -> None:
    """The measured answer with ONE key replaced or (value ``...``) removed."""
    row: dict[str, Any] = {
        **results("http://pages.example/lavaux")[0],
        "engine": "google",
        "engines": ["google"],
    }
    doc: dict[str, Any] = {
        "query": "q",
        "unresponsive_engines": [["google", "timeout"]],
    }
    for key, value in change.items():
        target = doc if key == "unresponsive_engines" else row
        if value is ...:
            target.pop(key)
        else:
            target[key] = value
    doc["results"] = [row]
    body = json.dumps(doc).encode()
    web.provider_answer = lambda: (200, {"content-type": "application/json"}, body)


class TestS1AWordIsWhatTheProviderSplits:
    @pytest.mark.parametrize("space", list(WHITESPACE.values()), ids=list(WHITESPACE))
    async def test_a_command_word_behind_any_whitespace_is_refused(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, space: str
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            response = post_search(client, {"query": f"lavaux{space}!go"})
            assert provider_requests(web) == []
            assert await spent(web) == 0
        assert response.status_code == 400
        assert response.json() == COMMAND

    def test_every_character_the_provider_splits_on_separates_a_word(self) -> None:
        """The identity pin: the provider's parser splits on whitespace as ``re`` defines
        it; every such character must separate a word here (29 code points measured, the
        same set in the image's interpreter)."""
        module = importlib.import_module(
            "audittrace.services.web_search.searxng_provider"
        )
        errors = importlib.import_module("audittrace.services.web_search.errors")
        provider = module.SearxngProvider("http://searxng.test")
        spaces = [c for c in map(chr, range(sys.maxunicode + 1)) if WHITE.fullmatch(c)]
        assert len(spaces) >= 29
        for space in spaces:
            with pytest.raises(errors.WebSearchError) as refused:
                provider.refuse_query(f"lavaux{space}!go")
            assert refused.value.param == "query", hex(ord(space))
        provider.refuse_query("lavaux e!f")

    @pytest.mark.parametrize(
        "query", ["lavaux \uff01go", "lavaux\u200b!go"], ids=["fullwidth", "zero-width"]
    )
    async def test_what_the_provider_does_not_split_is_an_ordinary_query(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, query: str
    ) -> None:
        """Measured on the pinned image: neither is a command there."""
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            response = post_search(client, {"query": query})
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["query"]["q"] == [query]


class TestS2TheReadingRule:
    def test_the_served_text_reads_a_failed_row_by_its_failure_class(
        self, app: Any
    ) -> None:
        route = importlib.import_module("audittrace.routes.web_search_policy")
        served = app.openapi()["paths"]["/system/web-search/read-policy"]["put"]
        for text in (route.__doc__ or "", served["description"]):
            assert flat(RULE) in flat(text)
            assert flat(SUPERSEDED) not in flat(text)


class TestS3TheRefusedQueryIsRecorded:
    async def test_the_row_of_a_refused_command_word_keeps_the_query(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV):
            response = post_search(client, {"query": "  !go lavaux "})
        assert response.status_code == 400
        (row,) = await all_rows()
        assert (row.status, row.failure_class, row.question) == (
            "failed",
            "web_search_bad_request",
            "!go lavaux",
        )
        assert row.error_detail == "invalid request: query"

    async def test_an_unstorable_query_is_still_not_stored(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): the rule that drops caller text is for these."""
        with world(monkeypatch, web_search_engines=CEILING_ENV):
            response = post_search(client, {"query": "x" * 401})
        assert response.status_code == 400
        (row,) = await all_rows()
        assert "xxxx" not in row.question


class TestS4AnUnknownShapeIsRefused:
    @pytest.mark.parametrize(
        "change",
        [
            {"engine": 7},
            {"engine": ""},
            {"engine": ["google"]},
            {"engines": "google"},
            {"engines": [7]},
            {"engines": {"google": True}},
            {"unresponsive_engines": {"google": "timeout"}},
            {"unresponsive_engines": ["google"]},
            {"unresponsive_engines": [["google"]]},
            {"unresponsive_engines": [[7, "timeout"]]},
            {"unresponsive_engines": [{"name": "google"}]},
        ],
        ids=[
            "engine-number",
            "engine-empty",
            "engine-list",
            "engines-text",
            "engines-number",
            "engines-map",
            "unresponsive-map",
            "unresponsive-names",
            "unresponsive-single",
            "unresponsive-number",
            "unresponsive-item-map",
        ],
    )
    async def test_a_present_key_in_another_shape_is_a_502(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            shaped(web, **change)
            response = post_search(client)
            assert web.page_requests() == []
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "web_search_bad_provider_body"
        (row,) = await all_rows()
        assert (row.failure_class, row.error_detail, row.web_search) == (
            "web_search_bad_provider_body",
            SHAPE_DETAIL,
            None,
        )

    @pytest.mark.parametrize("absent", ["engine", "engines", "unresponsive_engines"])
    async def test_an_absent_key_names_nothing(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, absent: str
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            shaped(web, **{absent: ...})
            response = post_search(client)
        assert response.status_code == 200, response.text
        (row,) = await all_rows()
        assert json.loads(row.web_search)["engines"]["sent"] == ["duckduckgo", "google"]

    async def test_without_a_ceiling_the_shape_is_not_read(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): a deployment without a ceiling behaves as before."""
        with world(monkeypatch) as web:
            shaped(web, engines="google")
            response = post_search(client)
        assert response.status_code == 200, response.text


class TestA2WithoutACeiling:
    async def test_a_command_word_is_sent_as_before(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): an empty ceiling is today's behaviour."""
        with world(monkeypatch) as web:
            response = post_search(client, {"query": "!go lavaux"})
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["query"]["q"] == ["!go lavaux"]


class TestA3AStalePolicy:
    async def test_a_snapshot_survives_an_outage_until_max_stale_then_fails_closed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reader = importlib.import_module("audittrace.services.runtime_config.reader")
        policy = importlib.import_module("audittrace.services.web_search.policy")
        now = [1000.0]
        monkeypatch.setattr(reader, "clock", lambda: now[0])
        with world(
            monkeypatch, policy=stored(["google"]), web_search_engines=CEILING_ENV
        ) as web:
            assert post_search(client).status_code == 200
            web.policy.data = ConnectionError("store down")
            now[0] += policy.MAX_STALE_S
            held = post_search(client)
            assert held.status_code == 200, held.text
            assert [r["query"]["engines"] for r in provider_requests(web)] == [
                ["google"],
                ["google"],
            ]
            now[0] += 1
            late = post_search(client)
            assert len(provider_requests(web)) == 2
        assert late.status_code == 503
        assert late.json() == UNRESOLVED
        rows = await all_rows()
        assert [r.failure_class for r in rows].count(
            "web_search_engines_unresolved"
        ) == 1
