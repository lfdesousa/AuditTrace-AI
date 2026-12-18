"""B6 #513 (operator decision 2026-12-18, F-SRCH-EMPTY): the SearXNG provider reads an
INFOBOX answer as a result. Measured on the laptop SearXNG (engines=wikipedia): ``results``
is empty and ``infoboxes`` holds one object with ``infobox`` (title), ``id`` (article URL),
``content`` (summary), ``urls`` and ``engine`` / ``engines``.

* a  an infobox-only answer is one result {title, url, content}, under the same cap and field set
* b  the infobox's engine is ANSWERED (and is checked against the selection like a result row)
* c  result rows first, then infoboxes; a URL already present is not added twice
* d  a present ``infoboxes`` key in another shape is a 502; an absent key names nothing; an
     infobox without a usable URL is skipped, never invented
* e  the stored record and the model context carry it like a result row; the page stage fetches it
"""

from __future__ import annotations

import importlib
import json
from typing import Any

import httpx
import pytest

from tests._evidence_rig import all_rows
from tests._web_search_rig import post_search, world

ARTICLE = "https://en.wikipedia.org/wiki/Artificial_Intelligence_Act"
BOX: dict[str, Any] = {
    "infobox": "Artificial Intelligence Act",
    "id": ARTICLE,
    "content": "The AI Act is a European Union regulation.",
    "img_src": "https://upload.example/x.png",
    "urls": [{"title": "Wikipedia", "url": ARTICLE}],
    "engine": "wikipedia",
    "url": None,
    "template": "infobox.html",
    "parsed_url": None,
    "title": "Artificial Intelligence Act",
    "engines": ["wikipedia"],
    "score": 1,
    "attributes": [],
}
ROW = {
    "title": "A row",
    "url": "https://pages.example/a",
    "content": "c",
    "engine": "duckduckgo",
    "engines": ["duckduckgo"],
}
SHAPE_DETAIL = "the provider reports its engines in a shape this service does not know"


def document(
    results: list[dict[str, Any]] | None = None,
    boxes: Any = ...,
    **more: Any,
) -> dict[str, Any]:
    doc: dict[str, Any] = {"query": "q", "results": results or [], **more}
    doc["infoboxes"] = [BOX] if boxes is ... else boxes
    if boxes is None:
        doc.pop("infoboxes")
    return doc


async def ask(
    body: dict[str, Any],
    *,
    max_results: int = 5,
    engines: tuple[str, ...] | None = None,
) -> Any:
    module = importlib.import_module("audittrace.services.web_search.searxng_provider")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as http:
        return await module.SearxngProvider("http://searxng.test").search(
            http,
            "q",
            max_results=max_results,
            language=None,
            timeout_s=5,
            engines=engines,
        )


def triples(answer: Any) -> list[tuple[str, str, str]]:
    return [(r.title, r.url, r.snippet) for r in answer.results]


class TestAInfoboxIsAResult:
    async def test_an_infobox_only_answer_is_one_result(self) -> None:
        answer = await ask(document())
        assert triples(answer) == [
            ("Artificial Intelligence Act", ARTICLE, BOX["content"])
        ]

    async def test_the_field_caps_of_a_result_row_apply(self) -> None:
        box = {**BOX, "infobox": "t" * 900, "content": "s" * 900}
        (result,) = (await ask(document(boxes=[box]))).results
        assert (len(result.title), len(result.snippet)) == (200, 500)

    async def test_a_url_over_its_cap_is_dropped_never_cut(self) -> None:
        box = {**BOX, "id": "https://en.wikipedia.org/" + "a" * 2100, "urls": []}
        assert (await ask(document(boxes=[box]))).results == []

    async def test_the_result_cap_counts_infoboxes_too(self) -> None:
        rows = [{**ROW, "url": f"https://pages.example/{i}"} for i in range(2)]
        answer = await ask(document(rows), max_results=2)
        assert [r.url for r in answer.results] == [r["url"] for r in rows]
        answer = await ask(document(rows[:1]), max_results=2)
        assert [r.url for r in answer.results] == [rows[0]["url"], ARTICLE]


class TestBTheInfoboxEngineAnswered:
    async def test_the_infobox_engine_is_answered(self) -> None:
        answer = await ask(document(), engines=("duckduckgo", "wikipedia"))
        assert (answer.answered, answer.unresponsive) == (("wikipedia",), ())

    async def test_engine_and_engines_both_count(self) -> None:
        box = {**BOX, "engine": "wikipedia", "engines": ["wikipedia", "wikidata"]}
        answer = await ask(
            document(boxes=[box]), engines=("wikidata", "wikipedia", "duckduckgo")
        )
        assert answer.answered == ("wikidata", "wikipedia")

    async def test_an_infobox_engine_outside_the_selection_is_a_502(self) -> None:
        errors = importlib.import_module("audittrace.services.web_search.errors")
        with pytest.raises(errors.WebSearchError) as refused:
            await ask(document(), engines=("duckduckgo",))
        assert refused.value.failure_class == "web_search_bad_provider_body"
        assert refused.value.error_detail == (
            "the provider reports an engine that was not selected"
        )

    async def test_an_infobox_without_a_url_still_answered(self) -> None:
        box = {**BOX, "id": None, "urls": []}
        answer = await ask(document(boxes=[box]), engines=("wikipedia",))
        assert (answer.results, answer.answered) == ([], ("wikipedia",))


class TestCOrderAndDedupe:
    async def test_results_first_then_infoboxes(self) -> None:
        answer = await ask(document([ROW]))
        assert [r.url for r in answer.results] == [ROW["url"], ARTICLE]

    async def test_a_url_already_a_result_row_is_not_added_twice(self) -> None:
        row = {**ROW, "url": ARTICLE}
        answer = await ask(document([row]))
        assert triples(answer) == [("A row", ARTICLE, "c")]

    async def test_two_infoboxes_of_one_url_give_one_result(self) -> None:
        answer = await ask(document(boxes=[BOX, {**BOX, "infobox": "Again"}]))
        assert triples(answer) == [
            ("Artificial Intelligence Act", ARTICLE, BOX["content"])
        ]


class TestDShapeAndUrl:
    @pytest.mark.parametrize(
        "change",
        [
            {"boxes": {"a": 1}},
            {"boxes": "text"},
            {"boxes": ["text"]},
            {"boxes": [{**BOX, "engine": 7}]},
            {"boxes": [{**BOX, "engine": ""}]},
            {"boxes": [{**BOX, "engines": "wikipedia"}]},
            {"boxes": [{**BOX, "engines": [7]}]},
        ],
        ids=[
            "map",
            "text",
            "item-text",
            "engine-number",
            "engine-empty",
            "engines-text",
            "engines-number",
        ],
    )
    async def test_a_present_key_in_another_shape_is_a_502(
        self, change: dict[str, Any]
    ) -> None:
        errors = importlib.import_module("audittrace.services.web_search.errors")
        with pytest.raises(errors.WebSearchError) as refused:
            await ask(document(**change), engines=("wikipedia",))
        assert refused.value.failure_class == "web_search_bad_provider_body"
        assert refused.value.error_detail == SHAPE_DETAIL

    async def test_an_absent_key_names_nothing(self) -> None:
        answer = await ask(document([ROW], None), engines=("duckduckgo",))
        assert (len(answer.results), answer.answered) == (1, ("duckduckgo",))

    async def test_an_empty_list_names_nothing(self) -> None:
        answer = await ask(document([ROW], []), engines=("duckduckgo",))
        assert (len(answer.results), answer.answered) == (1, ("duckduckgo",))

    @pytest.mark.parametrize(
        "box",
        [
            {**BOX, "id": None, "urls": []},
            {**BOX, "id": "", "urls": [{"url": "ftp://x.example/a"}]},
            {**BOX, "id": "not a url", "urls": [{"url": "/relative"}, "text", {}]},
            {**BOX, "id": 7, "urls": "text"},
            {k: v for k, v in BOX.items() if k not in ("id", "urls")},
        ],
        ids=["empty", "scheme", "no-host", "not-text", "keys-absent"],
    )
    async def test_an_infobox_without_a_usable_url_is_skipped(
        self, box: dict[str, Any]
    ) -> None:
        assert (await ask(document(boxes=[box]))).results == []

    async def test_the_url_falls_back_to_the_first_web_url_of_urls(self) -> None:
        other = "https://en.wikipedia.org/wiki/Other"
        box = {
            **BOX,
            "id": "urn:isbn:1",
            "urls": [{"url": "ftp://x"}, {"url": other}, {"url": ARTICLE}],
        }
        assert [r.url for r in (await ask(document(boxes=[box]))).results] == [other]

    async def test_a_box_without_text_fields_is_dropped_like_a_row(self) -> None:
        box = {**BOX, "infobox": None}
        assert (await ask(document(boxes=[box]))).results == []


class TestFDedupeOnKeptRowsOnly:
    """r2 F1 + A1: the dedupe set holds the URLs of the rows ``cap_results`` KEEPS."""

    @pytest.mark.parametrize("bad", [["x"], {"u": 1}], ids=["list", "dict"])
    @pytest.mark.parametrize("with_box", [True, False], ids=["infobox", "no-infobox"])
    async def test_a_non_text_url_row_is_dropped_not_a_crash(
        self, bad: Any, with_box: bool
    ) -> None:
        good = {**ROW, "url": "https://pages.example/ok"}
        boxes = ... if with_box else None
        answer = await ask(document([{**ROW, "url": bad}, good], boxes))
        expected = [good["url"], ARTICLE] if with_box else [good["url"]]
        assert [r.url for r in answer.results] == expected

    async def test_a_dropped_row_does_not_shadow_the_infobox(self) -> None:
        shadow = {**ROW, "title": None, "url": ARTICLE}
        answer = await ask(document([shadow]))
        assert triples(answer) == [
            ("Artificial Intelligence Act", ARTICLE, BOX["content"])
        ]

    async def test_a_kept_row_still_dedupes_the_infobox(self) -> None:
        answer = await ask(document([{**ROW, "url": ARTICLE}]))
        assert [r.url for r in answer.results] == [ARTICLE]


class TestGWithoutACeiling:
    """r2 F2: without an engine ceiling the infobox engine NAMES are not read (delta-1 S4
    is "with a ceiling"). The CONTAINER shape stays refused: ``infoboxes`` carries results."""

    @pytest.mark.parametrize(
        "box",
        [
            {**BOX, "engine": 7},
            {**BOX, "engine": ""},
            {**BOX, "engines": "wikipedia"},
            {**BOX, "engines": [7]},
        ],
        ids=["engine-number", "engine-empty", "engines-text", "engines-number"],
    )
    async def test_infobox_engine_names_are_not_read(self, box: dict[str, Any]) -> None:
        answer = await ask(document(boxes=[box]))
        assert answer.results[0].url == ARTICLE
        assert answer.answered == ()

    @pytest.mark.parametrize(
        "boxes", [{"a": 1}, "text", ["text"]], ids=["map", "text", "item-text"]
    )
    async def test_the_container_shape_is_a_502_without_a_ceiling(
        self, boxes: Any
    ) -> None:
        errors = importlib.import_module("audittrace.services.web_search.errors")
        with pytest.raises(errors.WebSearchError) as refused:
            await ask(document(boxes=boxes))
        assert refused.value.failure_class == "web_search_bad_provider_body"
        assert refused.value.error_detail == SHAPE_DETAIL


def provider_says(web: Any, body: dict[str, Any]) -> None:
    raw = json.dumps(body).encode()
    web.provider_answer = lambda: (200, {"content-type": "application/json"}, raw)


class TestEThroughTheRoute:
    async def test_the_record_and_the_context_carry_the_infobox_and_the_page_is_read(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        url = "http://en.wikipedia.org/wiki/Artificial_Intelligence_Act"
        with world(
            monkeypatch,
            web_search_engines='["duckduckgo", "wikipedia"]',
            hosts=("en.wikipedia.org",),
        ) as web:
            web.page("en.wikipedia.org/wiki/Artificial_Intelligence_Act")
            provider_says(
                web,
                document(
                    boxes=[{**BOX, "id": url, "urls": [{"title": "w", "url": url}]}],
                    unresponsive_engines=[["duckduckgo", "CAPTCHA"]],
                ),
            )
            response = post_search(client)
            fetched = web.page_requests()
        assert response.status_code == 200, response.text
        doc = response.json()
        assert doc["results"] == [
            {
                "rank": 1,
                "title": "Artificial Intelligence Act",
                "url": url,
                "snippet": BOX["content"],
            }
        ]
        assert doc["pages"][0]["fetch"] == "fetched"
        assert [r["host"] for r in fetched] == ["en.wikipedia.org"]
        assert BOX["content"] in doc["model_context"]
        (row,) = await all_rows()
        record = json.loads(row.web_search)
        assert [r["url"] for r in record["results"]] == [url]
        assert record["engines"] == {
            "sent": ["duckduckgo", "wikipedia"],
            "answered": ["wikipedia"],
            "unresponsive": ["duckduckgo"],
        }
        assert record["version"] == 1
        assert set(record["results"][0]) == {"rank", "title", "url", "snippet"}

    async def test_a_non_text_url_row_is_a_200_through_the_route(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good = {**ROW, "url": "http://pages.example/a"}
        with world(monkeypatch, hosts=("pages.example",)) as web:
            web.page("pages.example/a")
            provider_says(web, document([{**ROW, "url": ["x"]}, good], None))
            response = post_search(client)
        assert response.status_code == 200, response.text
        assert [r["url"] for r in response.json()["results"]] == [good["url"]]
