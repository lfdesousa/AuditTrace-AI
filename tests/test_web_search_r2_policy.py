"""B6 WEB-SEARCH-AUDITED S1 round 2, F2: the policy route's own admin check, behind the
scope dependency. The ``Security(validate_jwt, scopes=[...])`` dependency answers 403 first
for a token without the scope; the in-handler check is the second line (the identity the
handler resolved must itself hold the scope). A token that passed the first line with an
identity that does not hold the scope is exactly 403, and nothing is stored.

Falsifiability: delete the in-handler scope check and the identity without the scope is
answered 200 and written, so the test goes RED.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest

from audittrace.auth import require_user, validate_jwt
from audittrace.identity import UserContext
from tests._evidence_rig import all_rows, bearer
from tests._web_search_rig import world

POLICY_PATH = "/system/web-search/read-policy"
SUB = "00000000-0000-4000-8000-0000000000d4"


async def test_an_identity_without_the_admin_scope_is_403_behind_the_scope_dependency(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = client.app
    app.dependency_overrides[validate_jwt] = lambda: {"sub": SUB}
    app.dependency_overrides[require_user] = lambda: UserContext(
        user_id=SUB,
        username="operator",
        agent_type="test",
        scopes=("audittrace:query",),
        is_admin=False,
    )
    written: list[bytes] = []
    try:
        with world(monkeypatch):
            store = importlib.import_module("audittrace.services.runtime_config.store")
            monkeypatch.setattr(
                store, "write_object", lambda key, data: written.append(data) or '"x"'
            )
            response = client.put(
                POLICY_PATH,
                json={"schema": 1, "read_pages": True, "hosts": ["*"]},
                headers=bearer(SUB),
            )
    finally:
        app.dependency_overrides.pop(validate_jwt, None)
        app.dependency_overrides.pop(require_user, None)
    assert response.status_code == 403
    assert response.json()["detail"] == "Required scope: audittrace:admin"
    assert written == [] and await all_rows() == []
