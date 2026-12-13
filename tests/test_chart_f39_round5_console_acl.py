"""F39 round 5, D6: the console Redis ACL line must cover what the fork really uses.

The 2026-12-13 laptop run 2 exited the console LibreChat with ``NOPERM No
permissions to access a channel``. The fork at 9afd7c06f subscribes to
``subagent-task-control:*`` as well as ``stream:*``; measured on redis 7.2.5 it also
runs ``TIME`` inside Lua (job store, task routing: ``ACL failure in script``) and
``MULTI``/``EXEC`` (``@keyv/redis`` setMany). The measured surface, with source
references, is ``tests/fixtures/f39_console_redis_surface.json``.

The tests derive the expectation from that fixture and pin both directions: every
measured channel and command is granted, and nothing broader is (no ``&*``, ``~*``,
``+@all``, ``+info``, no extra channel or command). Falsifiability: each added token
was dropped once from both overlays; the results are in the build record.
Mocks: none, ``helm template`` renders the real overlays.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, CELLS, CHART_DIR, helm_template

OVERLAY_A = CHART_DIR / "values-redis-acl.yaml"
OVERLAY_C = CHART_DIR / "values-redis-acl-monitoring.yaml"
FIXTURE = Path(__file__).parent / "fixtures" / "f39_console_redis_surface.json"
ACL_ANNOTATION = "vault.hashicorp.com/agent-inject-template-users.acl"
CONSOLE_ON = (
    *BASE_SET,
    *CELLS["c4-vault-console"],
    "console.librechat.redis.enabled=true",
    "memoryServer.redis.username=memory-server",
)
OVERLAYS = pytest.mark.parametrize("overlay", [OVERLAY_A, OVERLAY_C], ids=["A", "C"])


def _surface() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())
    return data


def _console_tokens(overlay: Path) -> list[str]:
    tpl = ""
    for doc in helm_template(CONSOLE_ON, files=(overlay,)):
        if doc["kind"] == "StatefulSet" and doc["metadata"]["name"].endswith(
            "redis-master"
        ):
            tpl = doc["spec"]["template"]["metadata"]["annotations"][ACL_ANNOTATION]
    lines = [ln for ln in tpl.splitlines() if ln.startswith("user console ")]
    assert len(lines) == 1, "exactly one console ACL line must render"
    return lines[0].split()


def test_fixture_is_small_and_sourced() -> None:
    s = _surface()
    assert s["fork_commit"] == "9afd7c06f"
    assert len(s["channels"]) >= 2 and len(s["explicit_commands"]) >= 3
    for item in (*s["channels"], *s["explicit_commands"], s["key_prefix"]):
        assert item["source"], item


@OVERLAYS
def test_every_measured_channel_is_granted_and_nothing_else(overlay: Path) -> None:
    tokens = _console_tokens(overlay)
    granted = {t for t in tokens if t.startswith("&")}
    assert granted == {f"&{c['pattern']}" for c in _surface()["channels"]}
    assert "allchannels" not in tokens and "&*" not in tokens


@OVERLAYS
def test_key_patterns_are_the_prefix_and_the_measured_unprefixed_families(
    overlay: Path,
) -> None:
    s = _surface()
    tokens = _console_tokens(overlay)
    keys = [t for t in tokens if t[0] in "~%"]
    assert keys == [
        f"~{s['key_prefix']['pattern']}",
        *(f"~{u['pattern']}" for u in s["unprefixed_keys"]),
        *(f"~{f['prefix']}:*" for f in s["limiter_keys"]["families"]),
    ]
    assert "allkeys" not in tokens


@OVERLAYS
def test_commands_are_the_measured_set_and_dangerous_stays_denied(
    overlay: Path,
) -> None:
    s = _surface()
    tokens = _console_tokens(overlay)
    cmds = [t for t in tokens if t[0] in "+-"]
    cats_plus = {t for t in cmds if t.startswith("+@")}
    assert cats_plus == {f"+{c}" for c in s["categories"]}
    explicit = {t for t in cmds if t[0] == "+" and not t.startswith("+@")}
    assert explicit == {c["name"] for c in s["explicit_commands"]}
    assert "-@all" in cmds and "-@dangerous" in cmds
    # order matters in ACL rules: the explicit allows must come after -@dangerous.
    last_deny = max(i for i, t in enumerate(tokens) if t == "-@dangerous")
    for c in s["explicit_commands"]:
        assert tokens.index(c["name"]) > last_deny
    for denied in s["left_denied"]:
        assert denied["name"] not in cmds
    assert "+@all" not in cmds and "allcommands" not in tokens


def test_both_overlays_carry_the_same_console_line() -> None:
    assert _console_tokens(OVERLAY_A) == _console_tokens(OVERLAY_C)


def test_overlay_text_has_one_console_line_each() -> None:
    for overlay in (OVERLAY_A, OVERLAY_C):
        lines = [
            ln
            for ln in overlay.read_text().splitlines()
            if ln.strip().startswith("user console ")
        ]
        assert len(lines) == 1
    assert yaml.safe_load(OVERLAY_A.read_text()) is not None
