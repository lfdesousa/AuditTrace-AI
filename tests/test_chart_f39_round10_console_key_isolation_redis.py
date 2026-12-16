"""F39 round 10: real-Redis proof that user ``console`` cannot reach memory-server keys.

Starts the chart's own Redis image (``--network none``) with an ``--aclfile`` made of
the user lines each overlay RENDERS, plus one test-only admin user (overlay C's
``default`` is monitoring-only and may not run ``ACL DRYRUN``). Then:

* ``ACL DRYRUN console GET|SET <key>`` for every memory-server key shape, including
  a user sub ending in ``_limiter`` and ids containing ``_limiter:``, must answer
  that the user has no permission on the key;
* the same keys are refused to a REAL ``console`` connection (``NOPERM``);
* positive controls: ``lc::`` and every limiter family key are allowed, so a refusal
  is about the key pattern and not about the harness.

The reviewer's two reproductions are asserted by name. Mocks: none.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._redis_ephemeral import ephemeral_redis_acl
from tests.test_chart_f39_round8_limiter_redis import (
    _BY_NAME,
    PASSWORDS,
    _cli,
    _families,
    _rendered_acl,
)
from tests.test_chart_f39_round10_console_key_isolation import memory_server_keys

ADMIN = "dryrun-admin"
ADMIN_PW = "fake-dryrun-admin-pw"
REVIEWER_KEYS = (
    "audittrace:layer-cache:episodic:private:bob_limiter:list",
    "audittrace:tool-result:x_limiter:y",
)


def _acl_with_admin(overlay: Path) -> str:
    return _rendered_acl(overlay) + f"user {ADMIN} on >{ADMIN_PW} ~* &* +@all\n"


def _dryrun(name: str, command: str, key: str) -> str:
    out = subprocess.run(
        [
            "docker",
            "exec",
            name,
            "redis-cli",
            "--user",
            ADMIN,
            "--pass",
            ADMIN_PW,
            "--no-auth-warning",
            "ACL",
            "DRYRUN",
            "console",
            command,
            key,
            *(["v"] if command == "SET" else []),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return (out.stdout + out.stderr).strip()


@pytest.fixture(scope="module", params=["A", "C"], ids=["A", "C"])
def redis_name(request: pytest.FixtureRequest) -> Iterator[str]:
    with ephemeral_redis_acl(
        f"audittrace-r10-isolation-{request.param.lower()}-",
        _acl_with_admin(_BY_NAME[request.param]),
        ADMIN,
        ADMIN_PW,
    ) as name:
        yield name


def test_the_reviewers_two_keys_are_in_the_enumeration() -> None:
    keys = memory_server_keys()
    for k in REVIEWER_KEYS:
        assert k in keys


def test_dryrun_refuses_console_on_every_memory_server_key(redis_name: str) -> None:
    keys = memory_server_keys()
    assert len(keys) >= 20
    allowed = []
    for k in keys:
        for cmd in ("GET", "SET"):
            reply = _dryrun(redis_name, cmd, k)
            if "no permissions to access the" not in reply:
                allowed.append((cmd, k, reply))
    assert allowed == []


def test_dryrun_names_the_key_refusal_for_the_reviewers_keys(redis_name: str) -> None:
    for k in REVIEWER_KEYS:
        reply = _dryrun(redis_name, "GET", k)
        assert "no permissions to access the" in reply and "key" in reply, reply


def test_real_console_connection_gets_noperm_on_the_reviewers_keys(
    redis_name: str,
) -> None:
    for k in REVIEWER_KEYS:
        assert "NOPERM" in _cli(redis_name, "console", "GET", k)
        assert "NOPERM" in _cli(redis_name, "console", "SET", k, "x")
    # nothing was written by the refused SETs
    assert _cli(redis_name, ADMIN, "EXISTS", REVIEWER_KEYS[0]) in ("0", "(integer) 0")


def test_dryrun_controls_allow_the_prefix_and_every_limiter_family(
    redis_name: str,
) -> None:
    assert PASSWORDS["console"]
    assert _dryrun(redis_name, "GET", "lc::control") == "OK"
    families = _families()
    assert len(families) == 25
    refused = [
        f
        for f in families
        for k in (f"{f}:10.42.0.193", f"{f}:64f1c0ffee0000000000abcd")
        if _dryrun(redis_name, "GET", k) != "OK"
    ]
    assert refused == []
