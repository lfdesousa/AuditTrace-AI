"""F39 round 8, D8: the console Redis ACL must cover the rate-limiter keys.

Laptop check 5c (rev 333): every file upload failed with ``NOPERM No permissions to
access a key``; the Redis ACL LOG named ``file_upload_ip_limiter:10.42.0.193`` for
user ``console``. The fork's ``limiterCache`` sends rate-limit-redis commands
through ``ioredisClient.call(...)``, which ioredis does not key-prefix (measured in
the fixture's ``limiter_keys.why_unprefixed``), so every limiter key is
``<name>_limiter:<id>`` and never starts with ``lc::``. Round 6 trusted a source
comment that said otherwise.

The expectation comes from ``tests/fixtures/f39_console_redis_surface.json``
(``limiter_keys``: the 25 ``limiterCache`` call sites at fork 9afd7c06f with file and
line). Every family, with an IP and a user-id identifier, plus the live object, must
match a console key pattern under Redis glob rules, in both overlays; round 10 made
the patterns one anchored ``<family>:*`` each (no leading ``*``). The real-Redis
replay of rate-limit-redis's own scripts is
``tests/test_chart_f39_round8_limiter_redis.py``.
Mocks: none, ``helm template`` renders the overlays.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.test_chart_f39_round5_console_acl import FIXTURE, OVERLAYS
from tests.test_chart_f39_round6_console_keys import _key_patterns, _redis_glob

IP = "10.42.0.193"
USER_ID = "64f1c0ffee0000000000abcd"
LIVE_DENIED = "file_upload_ip_limiter:10.42.0.193"


def _limiter() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())["limiter_keys"]
    return data


def test_fixture_holds_the_live_object_and_every_family_with_a_source() -> None:
    lim = _limiter()
    assert lim["live_denied"] == LIVE_DENIED
    names = [f["prefix"] for f in lim["families"]]
    assert len(names) == 25 and len(set(names)) == 25
    assert all(n.endswith("_limiter") for n in names)
    assert "file_upload_ip_limiter" in names
    for fam in lim["families"]:
        assert fam["source"], fam
    for field in ("why_unprefixed", "key_shape", "commands"):
        assert lim[field], field


@OVERLAYS
def test_live_denied_limiter_key_is_covered(overlay: Path) -> None:
    assert any(_redis_glob(p, LIVE_DENIED) for p in _key_patterns(overlay))


@OVERLAYS
def test_every_limiter_family_is_covered_for_ip_and_user_identifiers(
    overlay: Path,
) -> None:
    patterns = _key_patterns(overlay)
    families = [f["prefix"] for f in _limiter()["families"]]
    assert families, "no limiter family to check"
    keys = [f"{fam}:{ident}" for fam in families for ident in (IP, USER_ID)]
    assert len(keys) == 50
    uncovered = [k for k in keys if not any(_redis_glob(p, k) for p in patterns)]
    assert uncovered == []


@OVERLAYS
def test_limiter_patterns_are_one_anchored_pattern_per_family(overlay: Path) -> None:
    patterns = _key_patterns(overlay)
    families = [f["prefix"] for f in _limiter()["families"]]
    assert "pattern" not in _limiter(), "the unanchored *_limiter:* glob is gone"
    for fam in families:
        assert f"{fam}:*" in patterns, fam
    assert "*_limiter:*" not in patterns
    assert "*" not in patterns and "*:*" not in patterns
    assert not any(p.startswith("*") for p in patterns)
    for foreign in ("limiter:x", "mylimiter:x", "x_limiter_y:1", "x_limiter"):
        assert not any(_redis_glob(p, foreign) for p in patterns), foreign
    # the round 8 hole: a memory-server key that merely contains "_limiter:"
    for hole in (
        "audittrace:layer-cache:episodic:private:bob_limiter:list",
        "audittrace:tool-result:x_limiter:y",
        "x_limiter:1",
        "a_login_limiter:1",
    ):
        assert not any(_redis_glob(p, hole) for p in patterns), hole
