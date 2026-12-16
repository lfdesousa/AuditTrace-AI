"""F39 round 9, D9: the console must keep reconnecting after a Redis restart.

Live (laptop run 5, helm rev 334): ``redis-master-0`` was recreated and the console
LibreChat logged ``ioredis giving up after 10 reconnection attempts`` and
``@keyv/redis client giving up after 10 reconnection attempts``, then
``Connection is closed`` on every request until a manual pod restart.

Cause, measured on the fork at 9afd7c06f: ``packages/api/src/cache/cacheConfig.ts``
``REDIS_RETRY_MAX_ATTEMPTS: math(process.env.REDIS_RETRY_MAX_ATTEMPTS, 10)`` ("0 =
infinite"); ``math("0", 10)`` returns ``0`` (the fallback applies only when the input
is absent, not a number, or not evaluable; ``packages/api/src/utils/math.ts:19-50``),
and the ioredis, cluster and ``@keyv/redis`` retry strategies only give up when the
value is above 0.

The chart sets ``REDIS_RETRY_MAX_ATTEMPTS`` from ``console.librechat.redis.retryMaxAttempts``
(default 0, retry forever; the delay stays at the fork's default cap) only when the
console uses Redis.

Neuters (each alone must redden): delete the env entry from the deployment template;
hard-code ``"10"`` instead of reading the value (the override test); render the entry
outside the Redis guard (the Redis-off test); drop the key from ``values.yaml`` (the
default test).
Mocks: none, ``helm template`` renders the real chart.
"""

from __future__ import annotations

from typing import Any

import yaml

from tests._chart_cells import BASE_SET, CELLS, CHART_DIR, helm_template
from tests.test_chart_f39_round5_console_acl import CONSOLE_ON, OVERLAY_A

ENV_NAME = "REDIS_RETRY_MAX_ATTEMPTS"
CONSOLE_OFF = (*BASE_SET, *CELLS["c4-vault-console"])


def _librechat_env(sets: tuple[str, ...], files: tuple[Any, ...]) -> dict[str, str]:
    docs = [
        d
        for d in helm_template(sets, files=files)
        if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-librechat")
    ]
    assert len(docs) == 1, f"expected one librechat Deployment, got {len(docs)}"
    containers = docs[0]["spec"]["template"]["spec"]["containers"]
    main = [c for c in containers if c["name"] == "librechat"]
    assert len(main) == 1, "expected exactly one librechat container"
    return {e["name"]: e.get("value", "") for e in main[0]["env"]}


def test_default_value_is_zero_retry_forever() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    assert values["console"]["librechat"]["redis"]["retryMaxAttempts"] == 0


def test_console_redis_on_renders_infinite_retry() -> None:
    env = _librechat_env(CONSOLE_ON, (OVERLAY_A,))
    assert env["USE_REDIS"] == "true"
    assert env[ENV_NAME] == "0"


def test_operator_can_bound_the_retries() -> None:
    sets = (*CONSOLE_ON, "console.librechat.redis.retryMaxAttempts=25")
    env = _librechat_env(sets, (OVERLAY_A,))
    assert env[ENV_NAME] == "25"


def test_console_redis_off_renders_no_retry_env() -> None:
    env = _librechat_env(CONSOLE_OFF, ())
    assert "USE_REDIS" not in env
    assert ENV_NAME not in env


def test_delay_cap_is_left_at_the_fork_default() -> None:
    env = _librechat_env(CONSOLE_ON, (OVERLAY_A,))
    assert "REDIS_RETRY_MAX_DELAY" not in env
