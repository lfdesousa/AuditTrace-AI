"""B6 ADDENDUM-4 builder additions: cases the spec's RED files leave unfalsified.

The controls of the RED files run WITHOUT a ceiling, where the engine rules are inactive by
design, so no mutation of those rules can turn them red. Each test here asks the same
question WITH a ceiling (or on the one path the control never reaches), so the named neuter
reddens it:

* ``X13`` a ``!`` anywhere in a word is a command -> ``test_a_bang_inside_a_word_...``;
* ``X8b`` a string selection is accepted as a one-name list ->
  ``test_a_selection_that_is_a_string_is_the_invalid_document``;
* ``X17b`` an absent selection without a ceiling sends an empty one ->
  ``test_a_policy_without_engines_and_no_ceiling_sends_nothing``;
* ``X17`` the same for a missing policy -> ``test_a_missing_policy_without_a_ceiling_...``;
* ``X16b`` the paid API is sent ``engines`` -> ``test_the_paid_api_is_never_sent_engines_...``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests._evidence_rig import all_rows
from tests._web_search_rig import post_search, world
from tests.test_web_search_engines_add4 import (
    CEILING_ENV,
    document,
    provider_requests,
    put,
)


async def test_a_bang_inside_a_word_is_an_ordinary_query_with_a_ceiling(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the FIRST character of a word is a command, also where the rule is active."""
    with world(monkeypatch, web_search_engines=CEILING_ENV) as web:
        response = post_search(client, {"query": "e!f a:b c<d"})
        (sent,) = provider_requests(web)
    assert response.status_code == 200, response.text
    assert sent["query"]["q"] == ["e!f a:b c<d"]
    assert sent["query"]["engines"] == ["duckduckgo,google"]


async def test_a_selection_that_is_a_string_is_the_invalid_document(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``"google"`` is a name inside the ceiling, but a selection is a LIST of names."""
    with world(monkeypatch, web_search_engines=CEILING_ENV):
        response = put(client, document("google"))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "web_search_policy_invalid"
    (row,) = await all_rows()
    assert row.failure_class == "web_search_policy_invalid"


async def test_a_policy_without_engines_and_no_ceiling_sends_nothing(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with world(monkeypatch) as web:
        response = post_search(client)
        (sent,) = provider_requests(web)
    assert response.status_code == 200, response.text
    assert "engines" not in sent["query"]
    (row,) = await all_rows()
    assert "engines" not in json.loads(row.web_search)


async def test_a_missing_policy_without_a_ceiling_sends_nothing(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with world(monkeypatch, policy=None) as web:
        response = post_search(client)
        (sent,) = provider_requests(web)
    assert response.status_code == 200, response.text
    assert "engines" not in sent["query"]
    (row,) = await all_rows()
    assert "engines" not in json.loads(row.web_search)


async def test_the_paid_api_is_never_sent_engines_whatever_the_policy_says(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored ``engines`` on a deployment with the paid API is the 503 of ADDENDUM-4 2.6;
    a policy without it sends the provider nothing about engines."""
    with world(monkeypatch, provider="api", policy=None) as web:
        response = post_search(client)
        (sent,) = provider_requests(web)
    assert response.status_code == 200, response.text
    assert sent["path"] == "/api"
    assert "engines" not in sent["query"]
