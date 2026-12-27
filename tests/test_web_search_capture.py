"""B6 WEB-SEARCH-AUDITED -- the capture is registered and can be read back (RED at base).

* the event class is registered at its four sites (the ``acl_authz`` / ``image_gen`` rule);
* the audit list and the evidence document serve the stored record, parsed;
* ``recall_recent_sessions`` shows a search of the session, by query, without page text;
* the session summariser is given the query and the page list, never the page text.

``TestM1`` is a MEASUREMENT that passes at base: ``load_sessions`` has no event-class filter.
"""

from __future__ import annotations

import importlib
import json
from typing import Any
from unittest.mock import patch

import pytest

from audittrace.identity import UserContext
from audittrace.routes.chat import _persist_interaction
from tests._evidence_rig import AUDIT_SCOPE, get
from tests._web_search_rig import QUERY, USER, post_search, world

# ADDENDUM-1: the audited policy write is its own class, so the closed set gains two names.
EIGHT = {
    "interaction",
    "security",
    "assessment",
    "memory_access",
    "acl_authz",
    "image_gen",
    "web_search",
    "policy_change",
}


def conversational() -> Any:
    """The REAL Postgres-backed service over the test database (the app container may hold
    a mock): the same class the deployed server builds."""
    from audittrace.dependencies import get_postgres_factory
    from audittrace.services.conversational import PostgresConversationalService

    return PostgresConversationalService(get_postgres_factory().get_session_factory())


def user() -> UserContext:
    return UserContext(
        user_id=USER,
        username="u",
        agent_type="test",
        scopes=frozenset({"memory:conversational:read-own"}),
        token_id="t",
        is_admin=False,
        extra={},
    )


class TestM1LoadSessionsHasNoEventClassFilter:
    async def test_a_non_chat_row_is_a_session_turn_today(self, client: Any) -> None:
        """Measured at base with the one non-chat class a route writes today (image_gen)."""
        await _persist_interaction(
            "p-m1",
            "s",
            "an image prompt",
            "",
            0,
            0,
            "sess-m1",
            "flux",
            USER,
            event_class="image_gen",
        )
        sessions = await conversational().load_sessions(user(), "p-m1", 5)
        assert [s["id"] for s in sessions] == ["sess-m1"]
        assert (
            sessions[0]["synthetic"] is True
            and "an image prompt" in sessions[0]["summary"]
        )


class TestAC10EventClass:
    def test_the_closed_set_gains_exactly_web_search_and_policy_change(self) -> None:
        from audittrace.routes.memory import _EVENT_CLASS_VALUES

        # IR-1 adds ``image_ingest``.
        assert _EVENT_CLASS_VALUES == EIGHT | {"image_ingest"}
        assert max(map(len, EIGHT)) <= 16  # interactions.event_class is String(16)

    def test_the_constant_is_named_and_imported_by_the_route(self) -> None:
        scan = importlib.import_module("audittrace.routes.memory_scan")
        route = importlib.import_module("audittrace.routes.web_search")
        assert scan.EVENT_CLASS_WEB_SEARCH == "web_search"
        assert route.EVENT_CLASS_WEB_SEARCH is scan.EVENT_CLASS_WEB_SEARCH
        assert (
            len(scan.EVENT_CLASS_WEB_SEARCH) <= 16
        )  # interactions.event_class is String(16)

    def test_the_audit_filter_names_it(self, client: Any) -> None:
        params = client.app.openapi()["paths"]["/interactions"]["get"]["parameters"]
        described = next(p for p in params if p["name"] == "event_class")["description"]
        assert "'web_search'" in described

    def test_the_optional_hash_fields_gain_exactly_web_search(self) -> None:
        from audittrace import integrity

        assert integrity._OPTIONAL_CONTENT_FIELDS == (
            "input_media",
            "output_media",
            "web_search",
        )
        assert len(integrity._CONTENT_FIELDS) == 16  # no existing row's hash moves

    async def test_a_chat_row_hashes_as_before(self, client: Any) -> None:
        from audittrace.integrity import content_hash

        fields = {
            "project": "p",
            "source": "s",
            "question": "q",
            "answer": "a",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "timestamp": "2026-12-15T00:00:00",
            "session_id": "x",
            "model": "m",
            "user_id": USER,
            "status": "success",
            "failure_class": None,
            "error_detail": None,
            "duration_ms": 1,
            "trace_id": None,
            "event_class": None,
        }
        assert content_hash({**fields, "web_search": None}) == content_hash(fields)
        assert content_hash({**fields, "web_search": "{}"}) != content_hash(fields)


class TestAC11ReadBack:
    async def test_the_audit_list_serves_the_record_parsed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch):
            row_id = post_search(client).json()["interaction_id"]
        listed = get(
            client, "/interactions?event_class=web_search", USER, AUDIT_SCOPE
        ).json()
        assert [i["id"] for i in listed["interactions"]] == [row_id]
        record = listed["interactions"][0]["web_search"]
        assert record["results"][0]["url"] == "http://pages.example/lavaux"
        assert len(record["pages"][0]["sha256"]) == 64

    async def test_the_evidence_document_serves_the_record_under_the_message(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _persist_interaction(
            "p",
            "s",
            "q",
            "tool call turn",
            1,
            1,
            "sess",
            "m",
            USER,
            client_message_id="m-b6",
        )
        with world(monkeypatch):
            post_search(client, headers={"X-AuditTrace-Message-Id": "m-b6"})
        document = get(client, "/evidence/messages/m-b6", USER, AUDIT_SCOPE).json()
        assert [r["interaction"]["event_class"] for r in document["rows"]] == [
            None,
            "web_search",
        ]
        shown = document["rows"][1]
        assert shown["interaction"]["question"] == QUERY
        assert shown["interaction"]["web_search"]["pages"][0]["fetch"] == "fetched"
        assert shown["integrity"]["recomputed"] == "match"
        assert (
            "web_search" in document["rows"][0]["interaction"]
            and document["rows"][0]["interaction"]["web_search"] is None
        )

    async def test_recall_shows_the_search_of_a_session(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from audittrace.tools.memory_handlers import recall_recent_sessions

        await _persist_interaction(
            "default",
            "librechat",
            "Bonjour",
            "Bonjour, comment puis-je aider ?",
            1,
            1,
            "sess-b6",
            "m",
            USER,
        )
        with world(monkeypatch):
            doc = post_search(client, headers={"X-Session-Id": "sess-b6"}).json()
        await _persist_interaction(
            "default", "librechat", "Merci", "Avec plaisir.", 1, 1, "sess-b6", "m", USER
        )
        with patch(
            "audittrace.tools.memory_handlers.get_conversational_service",
            conversational,
        ):
            result = await recall_recent_sessions(user(), {"project": "default"})
        match = next(m for m in result["matches"] if m["title"] == "sess-b6")
        assert f"Web search: {QUERY}" in match["snippet"]
        assert f"interaction {doc['interaction_id']}" in match["snippet"]
        assert "http://pages.example/lavaux" in match["snippet"]
        assert (
            "UNTRUSTED" not in match["snippet"]
            and "Visite des terrasses" not in match["snippet"]
        )

    async def test_a_session_whose_last_turn_is_a_search_does_not_summarise_the_page_text(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch):
            post_search(client, headers={"X-Session-Id": "sess-only-search"})
        sessions = await conversational().load_sessions(user(), "default", 5)
        only = next(s for s in sessions if s["id"] == "sess-only-search")
        assert (
            "UNTRUSTED" not in only["summary"]
            and "Visite des terrasses" not in only["summary"]
        )
        assert only["web_searches"][0]["query"] == QUERY
        assert set(only["web_searches"][0]) == {
            "interaction_id",
            "timestamp",
            "query",
            "status",
            "results",
            "pages_read",
            "urls",
        }

    async def test_a_summarised_session_also_lists_its_searches(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A session the background summariser already wrote (a ``sessions`` row) is served
        from that row; its searches must still be listed, or a search disappears from recall
        the moment its session is summarised."""
        from audittrace.db.models import SessionRecord
        from audittrace.dependencies import get_postgres_factory

        with world(monkeypatch):
            doc = post_search(client, headers={"X-Session-Id": "sess-real"}).json()
        async with get_postgres_factory().get_session_factory()() as db:
            db.add(
                SessionRecord(
                    id="sess-real",
                    project="default",
                    date="2026-12-15T10:00:00",
                    summary="Programme Lavaux.",
                    key_points="[]",
                    model="m",
                    user_id=USER,
                )
            )
            await db.commit()
        sessions = await conversational().load_sessions(user(), "default", 5)
        real = next(s for s in sessions if s["id"] == "sess-real")
        assert real["synthetic"] is False and real["summary"] == "Programme Lavaux."
        assert [w["interaction_id"] for w in real["web_searches"]] == [
            doc["interaction_id"]
        ]

    async def test_the_summariser_transcript_names_the_search_without_page_text(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from audittrace.services.session_summarizer import _format_transcript
        from tests._evidence_rig import all_rows

        with world(monkeypatch):
            post_search(client)
        transcript = _format_transcript(await all_rows())
        assert f"[web search] {QUERY}" in transcript
        assert "http://pages.example/lavaux" in transcript
        assert (
            "Visite des terrasses" not in transcript and "UNTRUSTED" not in transcript
        )


class TestAC12Realm:
    def realm(self) -> dict[str, Any]:
        from pathlib import Path

        loaded: dict[str, Any] = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "keycloak"
                / "realm-audittrace.json"
            ).read_text()
        )
        return loaded

    def client_of(self, name: str) -> dict[str, Any]:
        found: dict[str, Any] = next(
            c for c in self.realm()["clients"] if c["clientId"] == name
        )
        return found

    def test_the_scope_exists_and_is_in_the_token(self) -> None:
        scope = next(
            (
                s
                for s in self.realm()["clientScopes"]
                if s["name"] == "audittrace:web_search"
            ),
            None,
        )
        assert (
            scope is not None
            and scope["attributes"]["include.in.token.scope"] == "true"
        )

    def test_the_console_client_holds_it_by_default(self) -> None:
        assert (
            "audittrace:web_search"
            in self.client_of("audittrace-librechat")["defaultClientScopes"]
        )

    def test_the_exchange_audience_mints_exactly_it(self) -> None:
        minted = next(
            (
                c
                for c in self.realm()["clients"]
                if c["clientId"] == "audittrace-librechat-search"
            ),
            None,
        )
        assert minted is not None
        assert (minted["defaultClientScopes"], minted["optionalClientScopes"]) == (
            ["audittrace:web_search"],
            [],
        )
        assert (
            minted["attributes"]["token-exchange.authorized-source-client"]
            == "audittrace-librechat-bff"
        )
        assert (
            minted["standardFlowEnabled"],
            minted["directAccessGrantsEnabled"],
            minted["serviceAccountsEnabled"],
        ) == (False, False, False)

    def test_the_restricted_client_is_exactly_what_it_was(self) -> None:
        """SC-09: an equality pin, so NO scope can be added to it, whatever its name."""
        restricted = self.client_of("audittrace-restricted")
        assert restricted["defaultClientScopes"] == [
            "audittrace:query",
            "audittrace:context",
            "memory:conversational:read-own",
        ]
        assert restricted["optionalClientScopes"] == []

    def test_no_other_client_holds_it(self) -> None:
        holders = sorted(
            c["clientId"]
            for c in self.realm()["clients"]
            if "audittrace:web_search"
            in c.get("defaultClientScopes", []) + c.get("optionalClientScopes", [])
        )
        # operator ruling 2026-12-17: also OPTIONAL on the device-flow client (#513)
        assert holders == [
            "audittrace-librechat",
            "audittrace-librechat-search",
            "audittrace-opencode",
        ]
