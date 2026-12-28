"""The deploy runner's exit code tells the truth about a failed ``helm upgrade``.

A failed upgrade (timeout, release lock, anything non-zero) was recorded as
``flagged`` while ``main()`` returned 0, so a caller that reads the exit code
took the deploy for applied. It now has its own non-zero code, 9. The report and
the independent verifier are unchanged: the runner still does not certify health.

Every external effect is mocked with the helpers of ``tests/test_deploy_runner``.
Neuter: drop the ``helm_upgrade_failed`` branch in ``main()`` and every
``..._returns_nine`` id goes red.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.deploy import mesh, registry, runner
from scripts.deploy.runner import orchestrator
from tests.test_deploy_runner import (
    _OWNERSHIP_STDERR,
    _PINS_MATCH_9_9_9,
    _Dispatcher,
    _healthy_gate,
    _pinned_ref,
    _proc,
)

FAILURES = {
    "timeout": "Error: UPGRADE FAILED: context deadline exceeded",
    "locked": (
        "Error: UPGRADE FAILED: another operation (install/upgrade/rollback) "
        "is in progress"
    ),
    "ownership-after-one-adopt": _OWNERSHIP_STDERR,
}


def _run_main(
    upgrade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, _Dispatcher, dict[str, Any]]:
    disp = _Dispatcher(
        rules=[
            ("helm upgrade", upgrade),
            (
                "helm status",
                _proc(0, json.dumps({"version": 9, "info": {"status": "failed"}})),
            ),
            ("jsonpath={.spec.replicas}", _proc(0, "1")),
            ("status.phase", _proc(0, "Running")),
        ]
    )
    monkeypatch.setattr(runner, "_run", disp)
    monkeypatch.setattr(runner, "_sleep", lambda s: None)
    monkeypatch.setattr(registry, "resolve", lambda v, reg: _pinned_ref())
    monkeypatch.setattr(runner, "_read_chart_values", lambda *a, **k: _PINS_MATCH_9_9_9)
    monkeypatch.setattr(mesh, "MeshGate", lambda *a, **k: _healthy_gate())
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    out_dir = tmp_path / "runs"

    rc = runner.main(["--target-version", "v9.9.9", "--out-dir", str(out_dir)])

    reports = sorted(out_dir.glob("*.json"))
    assert reports, "positive control: the run wrote its report"
    return rc, disp, json.loads(reports[-1].read_text())


@pytest.mark.parametrize("kind", sorted(FAILURES))
def test_a_failed_helm_upgrade_returns_nine(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc, disp, report = _run_main(_proc(1, "", FAILURES[kind]), tmp_path, monkeypatch)

    upgrades = [c for c in disp.calls if c[:2] == ["helm", "upgrade"]]
    assert len(upgrades) == (2 if kind == "ownership-after-one-adopt" else 1)
    p2 = next(p for p in report["phases"] if p["name"] == "P2-chart-apply")
    assert p2["status"] == "flagged"
    assert rc == 9
    assert report["helm_upgrade_failed"] is True


def test_a_successful_helm_upgrade_does_not_return_nine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the same run with a good upgrade keeps its other exit codes."""
    rc, disp, report = _run_main(_proc(0, ""), tmp_path, monkeypatch)

    assert [c for c in disp.calls if c[:2] == ["helm", "upgrade"]]
    assert rc != 9
    assert report["helm_upgrade_failed"] is False
    assert rc == (8 if report["first_party_mismatch"] else 0)


def test_a_failed_upgrade_wins_over_a_first_party_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neuter: test the mismatch before the failed upgrade in ``main()`` -> 8."""
    monkeypatch.setattr(orchestrator, "mismatched_components", lambda rows: ["bff"])
    rc, _, report = _run_main(_proc(1, "", FAILURES["timeout"]), tmp_path, monkeypatch)

    assert report["first_party_mismatch"] is True, "positive control"
    assert report["helm_upgrade_failed"] is True
    assert rc == 9


def test_the_code_is_distinct_from_every_other_runner_exit() -> None:
    codes = [
        0,
        1,
        2,
        3,
        runner.MESH_UNSAFE_EXIT,
        runner.IMAGE_PIN_LAG_EXIT,
        runner.FIRST_PARTY_MISMATCH_EXIT,
        runner.HELM_UPGRADE_FAILED_EXIT,
    ]
    assert len(set(codes)) == len(codes)
    assert runner.HELM_UPGRADE_FAILED_EXIT == 9
