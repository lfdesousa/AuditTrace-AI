"""B6 WEB-SEARCH-AUDITED ADDENDUM-4 (operator, 2026-12-16): the SearXNG engine CEILING is a
deployment setting, the engine SELECTION is a field of the audited read-policy file.

* ceiling: ``web_search_engines`` (env ``AUDITTRACE_WEB_SEARCH_ENGINES``, a JSON list of
  SearXNG engine names), accepted only with ``web_search_provider = searxng``. Empty = this
  deployment selects no engines: nothing is sent, the row has no ``engines`` key.
* selection: the optional key ``engines`` of the read-policy document. Absent = the whole
  ceiling. A list that is not 1 to 32 distinct names is the INVALID document (400
  ``web_search_policy_invalid``); a name outside the ceiling is exactly 400
  ``web_search_engine_not_supported``, naming the allowed set, one failed row, nothing stored.
* every SearXNG request carries ``engines=`` (sorted, comma-joined); the search row records
  ``engines = {sent, answered, unresponsive}``; an engine the provider reports that was not
  sent fails the search closed (502 ``web_search_bad_provider_body``).
* a query word that starts with ``!`` is refused before anything is sent and before the rate
  budget is spent: the pinned SearXNG reads it as a command that overrides ``engines=``.
* a selection that cannot be resolved (a stored name outside the ceiling after a redeploy; a
  policy outcome that is neither valid nor ``missing``) is exactly 503
  ``web_search_engines_unresolved``: nothing is sent, one failed row.
* ONE policy snapshot, taken before the provider is called, decides the engines, the pages
  and the row.

Neuters (each alone MUST redden the named test; the measured table is in ADDENDUM-4):
* E1 send no ``engines=`` -> ``test_no_selection_sends_the_whole_ceiling``;
* E2 ignore the selection (always the ceiling) -> ``test_a_selection_narrows_what_is_sent``;
* E3 accept a name outside the ceiling on PUT ->
  ``test_a_selection_outside_the_ceiling_is_exactly_400_and_stores_nothing``;
* E4 intersect instead of failing closed ->
  ``test_a_stored_selection_outside_the_ceiling_fails_closed``;
* E5 treat an unknown outcome as "the whole ceiling" ->
  ``test_an_unknown_policy_outcome_fails_closed_when_a_ceiling_exists``;
* E6 drop the reported-engine pin -> ``test_an_engine_that_was_not_sent_fails_the_search_closed``;
* E7 drop the ``!`` refusal -> ``test_a_command_word_is_refused_before_anything_is_sent``;
* E8 read the policy after the provider call ->
  ``test_one_snapshot_decides_the_engines_the_pages_and_the_row``;
* E9 drop ``engines`` from the row -> ``test_the_row_records_sent_answered_and_unresponsive``;
* E10 accept ``web_search_engines`` with the paid API provider ->
  ``test_the_ceiling_is_a_setting_and_only_for_searxng``.
"""

from __future__ import annotations

import importlib
import json
import logging
from typing import Any

import httpx
import pytest

from audittrace import config
from audittrace.integrity import verify_content_hash
from tests._evidence_rig import all_rows, bearer, get, identity
from tests._web_search_rig import (
    QUERY,
    USER,
    error_of,
    post_search,
    results,
    sha256,
    world,
)
from tests.test_integrity_recipe_add3 import follow

ADMIN = "00000000-0000-4000-8000-0000000000c3"
POLICY_PATH = "/system/web-search/read-policy"
CEILING = ("google", "duckduckgo")
CEILING_ENV = json.dumps(list(CEILING))
HASH_INPUTS_SHA256 = "2fff711ecb33ee6b"
UNRESOLVED = {
    "error": {
        "message": (
            "The engine selection in force cannot be applied on this deployment. "
            "An administrator must store a read policy that names allowed engines."
        ),
        "type": "api_error",
        "param": None,
        "code": "web_search_engines_unresolved",
        "status": 503,
    }
}
COMMAND = {
    "error": {
        "message": (
            "A search query may not hold a word that starts with '!': the search provider "
            "of this deployment reads it as a command that selects engines."
        ),
        "type": "invalid_request_error",
        "param": "query",
        "code": "web_search_bad_request",
        "status": 400,
    }
}


def document(engines: Any = ..., hosts: tuple[str, ...] = ("pages.example",)) -> dict:
    doc: dict[str, Any] = {"schema": 1, "read_pages": True, "hosts": list(hosts)}
    if engines is not ...:
        doc["engines"] = engines
    return doc


def stored(engines: Any = ...) -> bytes:
    return json.dumps(document(engines)).encode()


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def put(client: Any, body: Any) -> Any:
    with identity(ADMIN, "audittrace:admin"):
        return client.put(POLICY_PATH, json=body, headers=bearer(ADMIN))


def provider_requests(web: Any) -> list[dict[str, Any]]:
    return [r for r in web.requests if r["path"] in ("/search", "/api")]


def searxng_answer(web: Any, *engines: str, unresponsive: tuple[str, ...] = ()) -> None:
    """The JSON shape of the pinned SearXNG (measured): every result carries ``engine`` and
    ``engines``; ``unresponsive_engines`` is a list of ``[name, reason]`` pairs."""
    rows = [
        {**row, "engine": engines[0], "engines": list(engines)}
        for row in results("http://pages.example/lavaux")
    ]
    body = json.dumps(
        {
            "query": QUERY,
            "results": rows if engines else [],
            "unresponsive_engines": [[n, "timeout"] for n in unresponsive],
        }
    ).encode()
    web.provider_answer = lambda: (200, {"content-type": "application/json"}, body)


async def spent(web: Any) -> int:
    return len(await web.redis.keys("*"))


class TestTheCeiling:
    def test_the_ceiling_is_a_setting_and_only_for_searxng(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def load(provider: str, engines: str) -> Any:
            monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_PROVIDER", provider)
            monkeypatch.setenv("AUDITTRACE_WEB_SEARCH_ENGINES", engines)
            return config.Settings()

        assert load("searxng", CEILING_ENV).web_search_engines == CEILING
        assert load("searxng", '["bing images", "brave.images", "1337x"]')
        assert config.Settings.model_fields["web_search_engines"].default == ()
        for provider, engines in [
            ("api", CEILING_ENV),
            ("", CEILING_ENV),
            ("searxng", '["a,b"]'),
            ("searxng", '["!go"]'),
            ("searxng", '["google", "google"]'),
            ("searxng", json.dumps([f"e{i}" for i in range(33)])),
        ]:
            with pytest.raises(ValueError):
                load(provider, engines)


class TestTheSelectionIsWrittenThroughTheAuditedPut:
    async def test_a_selection_inside_the_ceiling_is_stored_and_recorded(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = importlib.import_module("audittrace.services.runtime_config.store")
        written: list[bytes] = []
        body = document(["google"])
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            old_sha = sha256(web.policy.data)
            monkeypatch.setattr(
                store, "write_object", lambda key, data: written.append(data) or '"e"'
            )
            response = put(client, body)
        assert response.status_code == 200, response.text
        assert written == [canonical(body)]
        assert response.json() == {
            "outcome": "listed",
            "sha256": sha256(canonical(body)),
            "etag": '"e"',
            "previous_sha256": old_sha,
        }
        (row,) = await all_rows()
        assert (row.event_class, row.status) == ("policy_change", "success")
        assert json.loads(row.web_search) == {
            "version": 1,
            "kind": "policy_change",
            "old": {"outcome": "listed", "sha256": old_sha},
            "requested": {"outcome": "listed", "sha256": sha256(canonical(body))},
            "document": body,
        }
        assert verify_content_hash(row) is True

    @pytest.mark.parametrize(
        ("ceiling", "provider", "message"),
        [
            (
                CEILING_ENV,
                "searxng",
                "The read policy names a search engine this deployment does not allow. "
                "Allowed engines: duckduckgo, google.",
            ),
            (
                "[]",
                "api",
                "Engine selection is not supported by the search provider of this "
                "deployment.",
            ),
        ],
    )
    async def test_a_selection_outside_the_ceiling_is_exactly_400_and_stores_nothing(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        ceiling: str,
        provider: str,
        message: str,
    ) -> None:
        store = importlib.import_module("audittrace.services.runtime_config.store")
        policy = importlib.import_module("audittrace.services.web_search.policy")
        calls: list[str] = []
        body = document(["google", "bing"])
        with world(monkeypatch, provider=provider, web_search_engines=ceiling):
            monkeypatch.setattr(
                store, "write_object", lambda key, data: calls.append("store") or '"e"'
            )
            real_reset = policy.READER.reset
            monkeypatch.setattr(
                policy.READER, "reset", lambda: calls.append("reset") or real_reset()
            )
            response = put(client, body)
        assert response.status_code == 400
        assert response.json() == {
            "error": {
                "message": message,
                "type": "invalid_request_error",
                "param": "engines",
                "code": "web_search_engine_not_supported",
                "status": 400,
            }
        }
        assert calls == []
        (row,) = await all_rows()
        assert (row.event_class, row.status, row.failure_class, row.user_id) == (
            "policy_change",
            "failed",
            "web_search_engine_not_supported",
            ADMIN,
        )
        assert json.loads(row.web_search) == {
            "version": 1,
            "kind": "policy_change",
            "requested": {"outcome": "listed", "sha256": sha256(canonical(body))},
        }
        assert "bing" not in (row.error_detail or "") and "bing" not in row.question

    @pytest.mark.parametrize(
        "engines",
        [
            [],
            "google",
            ["a,b"],
            ["google", "google"],
            [7],
            [f"e{i}" for i in range(33)],
        ],
    )
    async def test_a_malformed_selection_is_the_invalid_document(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, engines: Any
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV):
            response = put(client, document(engines))
        assert response.status_code == 400
        assert error_of(response)["code"] == "web_search_policy_invalid"
        (row,) = await all_rows()
        assert (row.failure_class, row.web_search) == (
            "web_search_policy_invalid",
            None,
        )

    def test_the_failure_classes_are_the_closed_set_of_four(self) -> None:
        route = importlib.import_module("audittrace.routes.web_search_policy")
        assert route.FAILURE_CLASSES == frozenset(
            {
                "web_search_policy_invalid",
                "web_search_policy_not_recorded",
                "web_search_policy_store_failed",
                "web_search_engine_not_supported",
            }
        )
        assert all(len(code) <= 32 for code in route.FAILURE_CLASSES)

    async def test_a_document_without_engines_is_still_valid(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): the three-key document keeps its meaning."""
        store = importlib.import_module("audittrace.services.runtime_config.store")
        with world(monkeypatch):
            monkeypatch.setattr(store, "write_object", lambda key, data: '"e"')
            response = put(client, document())
        assert response.status_code == 200, response.text


class TestEverySearchNamesItsEngines:
    async def test_no_selection_sends_the_whole_ceiling(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            response = post_search(client)
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["query"]["engines"] == ["duckduckgo,google"]
        (row,) = await all_rows()
        assert json.loads(row.web_search)["engines"]["sent"] == ["duckduckgo", "google"]

    async def test_a_missing_policy_sends_the_whole_ceiling(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch, policy=None, web_search_engines=CEILING_ENV) as web:
            response = post_search(client)
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["query"]["engines"] == ["duckduckgo,google"]

    async def test_a_selection_narrows_what_is_sent(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(
            monkeypatch, policy=stored(["google"]), web_search_engines=CEILING_ENV
        ) as web:
            response = post_search(client)
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["query"]["engines"] == ["google"]
        (row,) = await all_rows()
        record = json.loads(row.web_search)
        assert record["engines"]["sent"] == ["google"]
        assert record["policy"]["sha256"] == sha256(stored(["google"]))

    async def test_the_row_records_sent_answered_and_unresponsive(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hash_inputs = importlib.import_module(
            "audittrace.services.evidence.integrity_view"
        ).HASH_INPUTS
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            searxng_answer(web, "duckduckgo", unresponsive=("google",))
            response = post_search(client)
            assert response.status_code == 200, response.text
            (row,) = await all_rows()
            record = json.loads(row.web_search)
            assert record["engines"] == {
                "sent": ["duckduckgo", "google"],
                "answered": ["duckduckgo"],
                "unresponsive": ["google"],
            }
            assert record["version"] == 1
            assert "engines" not in response.json()
            assert verify_content_hash(row) is True
            served = get(client, f"/evidence/interactions/{row.id}", USER).json()
        # the served recipe is ADDENDUM-3's, unchanged, and a third party reproduces the row
        assert sha256(hash_inputs.encode("utf-8"))[:16] == HASH_INPUTS_SHA256
        assert served["integrity"]["recomputed"] == "match"
        assert served["interaction"]["web_search"]["engines"] == record["engines"]
        assert (
            follow(
                served["integrity"]["hash_inputs"],
                served["interaction"],
                served["integrity"]["hashed_fields"],
            )
            == row.content_hash
        )

    async def test_without_a_ceiling_nothing_is_sent_and_the_row_has_no_engines_key(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): a deployment without a ceiling behaves as before."""
        with world(monkeypatch) as web:
            response = post_search(client)
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert "engines" not in sent["query"]
        (row,) = await all_rows()
        assert "engines" not in json.loads(row.web_search)

    async def test_the_paid_api_is_never_sent_engines(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control)."""
        with world(monkeypatch, provider="api") as web:
            response = post_search(client)
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["path"] == "/api" and "engines" not in sent["query"]

    @pytest.mark.parametrize("where", ["engine", "engines", "unresponsive"])
    async def test_an_engine_that_was_not_sent_fails_the_search_closed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, where: str
    ) -> None:
        with world(
            monkeypatch, policy=stored(["google"]), web_search_engines=CEILING_ENV
        ) as web:
            if where == "unresponsive":
                searxng_answer(web, "google", unresponsive=("duckduckgo",))
            elif where == "engine":
                searxng_answer(web, "duckduckgo")
            else:
                searxng_answer(web, "google", "duckduckgo")
            response = post_search(client)
            assert web.page_requests() == []
        assert response.status_code == 502
        assert error_of(response)["code"] == "web_search_bad_provider_body"
        assert "results" not in response.json()
        (row,) = await all_rows()
        assert (row.status, row.failure_class, row.web_search) == (
            "failed",
            "web_search_bad_provider_body",
            None,
        )
        assert (
            row.error_detail == "the provider reports an engine that was not selected"
        )

    @pytest.mark.parametrize("query", ["!go lavaux", "lavaux !!g", "lavaux !important"])
    async def test_a_command_word_is_refused_before_anything_is_sent(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, query: str
    ) -> None:
        with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
            response = post_search(client, {"query": query})
            assert provider_requests(web) == []
            assert await spent(web) == 0
        assert response.status_code == 400
        assert response.json() == COMMAND
        (row,) = await all_rows()
        assert (row.status, row.failure_class) == ("failed", "web_search_bad_request")

    async def test_a_bang_inside_a_word_is_an_ordinary_query(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): only the FIRST character of a word is a command."""
        with world(monkeypatch) as web:
            response = post_search(client, {"query": "e!f a:b c<d"})
            (sent,) = provider_requests(web)
        assert response.status_code == 200, response.text
        assert sent["query"]["q"] == ["e!f a:b c<d"]


class TestASelectionThatCannotBeResolvedFailsClosed:
    async def _refused(self, client: Any, web: Any) -> None:
        response = post_search(client)
        assert response.status_code == 503
        assert response.json() == UNRESOLVED
        assert provider_requests(web) == [] and web.page_requests() == []
        assert await spent(web) == 0
        (row,) = await all_rows()
        assert (row.event_class, row.status, row.failure_class, row.web_search) == (
            "web_search",
            "failed",
            "web_search_engines_unresolved",
            None,
        )
        assert "bing" not in (row.error_detail or "")

    async def test_a_stored_selection_outside_the_ceiling_fails_closed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ceiling shrank at a redeploy; the stored policy still names the old engine."""
        with world(
            monkeypatch,
            policy=stored(["google", "bing"]),
            web_search_engines=CEILING_ENV,
        ) as web:
            await self._refused(client, web)

    @pytest.mark.parametrize(
        "policy",
        [ConnectionError("store down"), b"{not json", b'{"schema": 2}', b"x" * 70_000],
        ids=["unreadable", "invalid_json", "invalid_schema", "too_large"],
    )
    async def test_an_unknown_policy_outcome_fails_closed_when_a_ceiling_exists(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, policy: Any
    ) -> None:
        with world(monkeypatch, policy=policy, web_search_engines=CEILING_ENV) as web:
            await self._refused(client, web)

    async def test_a_stored_selection_without_a_ceiling_is_never_silently_ignored(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The paid API has no engines: a stored selection is refused, not dropped."""
        with world(monkeypatch, provider="api", policy=stored(["google"])) as web:
            await self._refused(client, web)

    async def test_without_a_ceiling_an_unknown_outcome_still_searches(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GREEN at base (control): the page fail-safe of ADDENDUM-1 is unchanged."""
        with world(monkeypatch, policy=b"{not json") as web:
            response = post_search(client)
            assert web.page_requests() == []
        assert response.status_code == 200, response.text

    def test_the_new_class_is_in_the_closed_sets(self) -> None:
        errors = importlib.import_module("audittrace.services.web_search.errors")
        metric = importlib.import_module("audittrace.services.web_search.metric")
        assert "web_search_engines_unresolved" in errors.FAILURE_CLASSES
        assert len(errors.FAILURE_CLASSES) == 10
        assert all(len(code) <= 32 for code in errors.FAILURE_CLASSES)
        metric.record_search("query", "web_search_engines_unresolved")
        with pytest.raises(ValueError):
            metric.record_search("query", "google")


class TestOneSnapshot:
    async def test_one_snapshot_decides_the_engines_the_pages_and_the_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A policy change lands while the provider is answering: the request keeps the
        snapshot it took before it called the provider."""
        policy = importlib.import_module("audittrace.services.web_search.policy")
        first = stored(["google"])
        second = json.dumps(document(["duckduckgo"], hosts=())).encode()
        with world(monkeypatch, policy=first, web_search_engines=CEILING_ENV) as web:

            def answer_and_change() -> tuple[int, dict[str, str], bytes]:
                web.policy.data = second
                policy.READER.reset()
                return web.provider_body("/search")

            web.provider_answer = answer_and_change
            response = post_search(client)
            (sent,) = provider_requests(web)
            pages = web.page_requests()
        assert response.status_code == 200, response.text
        assert sent["query"]["engines"] == ["google"]
        assert len(pages) == 1, "the first policy lists pages.example; the second none"
        (row,) = await all_rows()
        record = json.loads(row.web_search)
        assert record["policy"]["sha256"] == sha256(first)
        assert record["engines"]["sent"] == ["google"]


class TestTelemetry:
    async def test_names_stay_out_of_metrics_and_spans_and_the_log_names_its_caller(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from audittrace import telemetry

        metric = importlib.import_module("audittrace.services.web_search.metric")
        attributes: list[dict[str, Any]] = []
        labels: list[dict[str, str]] = []
        real = telemetry.set_current_span_attributes

        def recording(values: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
            attributes.append(dict(values))
            return real(values, *args, **kwargs)

        monkeypatch.setattr(telemetry, "set_current_span_attributes", recording)
        monkeypatch.setattr(
            metric._web_search_total, "add", lambda n, values: labels.append(values)
        )
        with (
            caplog.at_level(logging.INFO),
            world(monkeypatch, web_search_engines=CEILING_ENV),
        ):
            response = post_search(client)
        assert response.status_code == 200, response.text
        assert labels and all(set(entry) == {"stage", "status"} for entry in labels)
        flat = json.dumps([attributes, labels])
        assert "duckduckgo" not in flat and "google" not in flat
        assert {"audittrace.web_search.engines_sent": 2}.items() <= {
            k: v for entry in attributes for k, v in entry.items()
        }.items()
        (line,) = [r for r in caplog.records if r.getMessage() == "web search answered"]
        assert line.__dict__["engines"] == ["duckduckgo", "google"]
        assert {"user_id", "session_id", "trace_id"} <= set(line.__dict__)


class TestTheProviderReadsTheRealShape:
    async def test_the_pin_reads_engine_engines_and_unresponsive_pairs(self) -> None:
        """The shape measured on the pinned image (ADDENDUM-4 section 1): ``engine`` a
        string, ``engines`` a list, ``unresponsive_engines`` a list of [name, reason]."""
        module = importlib.import_module(
            "audittrace.services.web_search.searxng_provider"
        )
        body = {
            "query": "alpha",
            "results": [
                {
                    "title": "t",
                    "url": "https://pages.example/a",
                    "content": "c",
                    "engine": "google",
                    "engines": ["google", "duckduckgo"],
                }
            ],
            "unresponsive_engines": [["brave", "Suspended: HTTP connection error"]],
        }
        seen: list[httpx.URL] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url)
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            provider = module.SearxngProvider("http://searxng.test")
            answer = await provider.search(
                http,
                "alpha",
                max_results=5,
                language=None,
                timeout_s=5,
                engines=("brave", "duckduckgo", "google"),
            )
            assert seen[0].params["engines"] == "brave,duckduckgo,google"
            assert (answer.answered, answer.unresponsive) == (
                ("duckduckgo", "google"),
                ("brave",),
            )
            assert [r.url for r in answer.results] == ["https://pages.example/a"]
            errors = importlib.import_module("audittrace.services.web_search.errors")
            with pytest.raises(errors.WebSearchError) as refused:
                await provider.search(
                    http,
                    "alpha",
                    max_results=5,
                    language=None,
                    timeout_s=5,
                    engines=("google",),
                )
        assert refused.value.failure_class == "web_search_bad_provider_body"
