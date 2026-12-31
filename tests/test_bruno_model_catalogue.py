"""I3 WU-C5: the Bruno requests of the runtime model catalogue (ADDENDUM-2 section 9).

No tracked request may send the literal route name: a catalogue that does not list it
refuses the turn, so every chat request takes ``{{chatModel}}``. The ``tests`` blocks of the
new requests run under node with stubbed Bruno globals.

Neuters: restore one literal; accept any status in ``chat/32`` or ``system/07``; drop the
equality assert of ``chat/01``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests._bruno_node import run_block

COLLECTION = Path(__file__).resolve().parents[1] / "bruno" / "audittrace"
REQUESTS = sorted(
    p for p in COLLECTION.rglob("*.bru") if p.parent.name != "environments"
)
LITERAL_MODEL = re.compile(r"""["']?\bmodel["']?\s*:\s*["']audittrace-default["']""")


def test_no_request_sends_the_literal_route_name() -> None:
    offenders = [
        str(p.relative_to(COLLECTION))
        for p in REQUESTS
        if LITERAL_MODEL.search(p.read_text(encoding="utf-8"))
    ]
    takes_variable = [
        p for p in REQUESTS if "{{chatModel}}" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []
    assert len(takes_variable) >= 25, len(takes_variable)


@pytest.mark.parametrize("name", ["cluster", "cluster-session-e2e", "local"])
def test_every_environment_defines_the_variables(name: str) -> None:
    text = (COLLECTION / "environments" / f"{name}.bru").read_text(encoding="utf-8")
    for variable in ("chatModel:", "catalogueDocument:", "catalogueIds:"):
        assert variable in text, (name, variable)


def _outcomes(path: str, fixture: dict[str, Any]) -> dict[str, str]:
    result = run_block(COLLECTION / path, "tests", fixture)
    assert result["results"], f"{path}: no test ran"
    return dict(result["results"])


def _listing(*ids: str, owner: str = "audittrace") -> dict[str, Any]:
    data = [
        {"id": i, "object": "model", "owned_by": owner, "default": n == 0}
        for n, i in enumerate(ids)
    ]
    return {"object": "list", "data": data}


PIN = "the ids equal the enabled catalogue ids, default first"


@pytest.mark.parametrize(
    "fixture",
    [
        {"env": {"catalogueIds": "qwen,apertus"}},
        {"vars": {"catalogueEnabledIds": "qwen,apertus"}},
    ],
    ids=["env", "from-system-04"],
)
def test_list_models_pins_the_catalogue_ids(fixture: dict[str, Any]) -> None:
    good = _outcomes(
        "chat/01-list-models.bru",
        fixture | {"status": 200, "body": _listing("qwen", "apertus")},
    )
    assert good[PIN] == "pass"
    for ids in (("qwen",), ("apertus", "qwen"), ("qwen", "apertus", "extra")):
        bad = _outcomes(
            "chat/01-list-models.bru",
            fixture | {"status": 200, "body": _listing(*ids)},
        )
        assert bad[PIN].startswith("fail"), ids


def test_list_models_asserts_no_pin_without_a_catalogue() -> None:
    outcomes = _outcomes(
        "chat/01-list-models.bru",
        {"status": 200, "body": _listing("whatever", owner="llamacpp")},
    )
    assert outcomes[PIN] == "pass"


def test_system_04_stashes_the_enabled_ids_default_first() -> None:
    document = {
        "version": 1,
        "models": [
            {"id": "a", "enabled": True, "default": False},
            {"id": "off", "enabled": False, "default": False},
            {"id": "b", "enabled": True, "default": True},
        ],
    }
    body = {
        "document": document,
        "sha256": "0" * 64,
        "outcome": "valid",
        "source": "object",
    }
    result = run_block(
        COLLECTION / "system/04-model-catalogue-get.bru",
        "tests",
        {"status": 200, "body": body},
    )
    assert {r for _n, r in result["results"]} == {"pass"}, result["results"]
    assert result["vars"]["catalogueEnabledIds"] == "b,a"


def test_system_05_sends_the_document_of_the_variable() -> None:
    document = {"version": 1, "models": [{"id": "a", "default": True}]}
    result = run_block(
        COLLECTION / "system/05-model-catalogue-put.bru",
        "script:pre-request",
        {"env": {"catalogueDocument": json.dumps(document)}},
    )
    assert result["sent"]["body"] == document
    refused = run_block(
        COLLECTION / "system/05-model-catalogue-put.bru",
        "script:pre-request",
        {"env": {"catalogueDocument": ""}},
        check=False,
    )
    assert "catalogueDocument" in json.dumps(refused)
    assert not refused.get("sent", {}).get("body")


@pytest.mark.parametrize(
    ("path", "status", "body", "other"),
    [
        (
            "system/05-model-catalogue-put.bru",
            200,
            {"sha256": "a" * 64, "etag": '"e"', "previous_sha256": None},
            503,
        ),
        (
            "system/06-model-catalogue-put-invalid.bru",
            400,
            {"error": {"code": "model_catalogue_invalid"}},
            200,
        ),
        (
            "system/07-model-catalogue-refused-without-admin.bru",
            403,
            {"detail": "Required scope: audittrace:admin"},
            400,
        ),
        (
            "chat/32-chat-model-not-offered.bru",
            404,
            {"error": {"code": "model_not_found", "param": "model"}},
            400,
        ),
    ],
)
def test_new_requests_pin_the_exact_status(
    path: str, status: int, body: dict[str, Any], other: int
) -> None:
    fixture = {"status": status, "body": body}
    assert set(_outcomes(path, fixture).values()) == {"pass"}
    wrong = _outcomes(path, fixture | {"status": other})
    assert any(v.startswith("fail") for v in wrong.values()), path
