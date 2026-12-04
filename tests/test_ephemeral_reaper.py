"""The session-start reaper removes dead owners' containers and nothing else
(PG-EPHEMERAL-ORPHANS R3'/R3''). Fake-docker tests are daemon-free; the last test
needs a real daemon and removes only what it creates.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tests import _ephemeral_owner, _ephemeral_reaper, conftest
from tests._ephemeral_owner import OWNER_LABEL
from tests._ephemeral_reaper import ReapReport, reap_dead_owner_containers
from tests._fake_docker import hermetic_path, write_shim
from tests._pg_ephemeral import ephemeral_postgres

REPO_ROOT = Path(__file__).resolve().parent.parent
_UNRESTRICTED = "proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\n"

_FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls.log"
case "$1" in
  info) exit 0 ;;
  context) echo "${FAKE_ENDPOINT:-unix:///var/run/docker.sock}"; exit 0 ;;
  ps) cat "$FAKE_DIR/ps"; exit 0 ;;
  inspect)
    f="$FAKE_DIR/inspect-${@: -1}"
    if [ -f "$f" ]; then cat "$f"; exit 0; fi
    echo "${FAKE_INSPECT_ERR:-}" >&2
    exit 1 ;;
  rm)
    if [ -n "${FAKE_RM_ERR:-}" ]; then echo "$FAKE_RM_ERR" >&2; exit 1; fi
    exit 0 ;;
esac
exit 1
"""

_DOCKER = shutil.which("docker") is not None
if _DOCKER:
    try:
        subprocess.run(["docker", "info"], check=True, capture_output=True, timeout=10)
    except Exception:
        _DOCKER = False

requires_docker = pytest.mark.skipif(not _DOCKER, reason="docker unavailable")


def _own_label() -> str:
    label = _ephemeral_owner.owner_label_value()
    assert label is not None
    return label


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``docker`` first on PATH that logs argv; returns the data dir."""
    bin_dir = tmp_path / "bin"
    write_shim(bin_dir, _FAKE_DOCKER)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("PATH", hermetic_path(bin_dir))
    monkeypatch.setenv("FAKE_DIR", str(data))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("FAKE_ENDPOINT", raising=False)
    monkeypatch.setattr(_ephemeral_reaper, "read_proc_mounts", lambda: _UNRESTRICTED)
    return data


def _calls(data: Path) -> list[str]:
    log = data / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _container(data: Path, cid: str, name: str, label: str | None) -> None:
    (data / f"inspect-{cid}").write_text(f"/{name} {label or ''}\n")


def test_reaper_removes_dead_owner_labelled_containers_only(fake_docker: Path):
    """A dead owner, B this process, C no label, D other boot, E malformed, F inspect
    fails. Neuters: N4 drop the alive check -> B removed; N5 drop the label
    requirement -> C removed; N6 ``-fv``->``-f``; N10 boot_id mismatch -> DEAD (D
    removed); N13 remove by name."""
    boot_id, pidns, _, start = _own_label().split(":")
    gone = int(Path("/proc/sys/kernel/pid_max").read_text()) + 1
    ids = {k: k * 12 for k in "abcdef"}
    (fake_docker / "ps").write_text("\n".join(ids.values()) + "\n")
    _container(
        fake_docker,
        ids["a"],
        "audittrace-dead-pg-1",
        f"{boot_id}:{pidns}:{gone}:{start}",
    )
    _container(fake_docker, ids["b"], "audittrace-live-pg-2", _own_label())
    _container(fake_docker, ids["c"], "audittrace-nolabel-pg-3", None)
    _container(
        fake_docker,
        ids["d"],
        "audittrace-otherboot-pg-4",
        f"other-boot:{pidns}:{gone}:{start}",
    )
    _container(fake_docker, ids["e"], "audittrace-malformed-pg-5", "1:2:3")
    # F: no inspect file -> `docker inspect` exits 1

    report = reap_dead_owner_containers(emit=lambda _line: None)

    removals = [c for c in _calls(fake_docker) if c.startswith("rm ")]
    assert removals == [f"rm -fv {ids['a']}"]
    assert (report.reaped, report.kept) == (1, 5)
    assert report.skipped is None
    text = "\n".join(report.lines)
    assert f"reaped {ids['a'][:12]} audittrace-dead-pg-1 owner=" in text
    for key, why in (
        ("b", "owner alive"),
        ("c", "no owner label"),
        ("d", "other boot"),
        ("e", "malformed"),
    ):
        assert f"kept {ids[key][:12]}" in text and why in text
    assert f"kept {ids['f'][:12]} ? inspect failed" in text
    assert "audittrace-dead-pg-1" not in "\n".join(removals)


def test_reaper_lists_only_the_owner_labelled_containers(fake_docker: Path):
    """Neuter: drop ``--filter label=`` -> the reaper would list foreign containers."""
    (fake_docker / "ps").write_text("")
    reap_dead_owner_containers(emit=lambda _line: None)
    assert f"ps -aq --filter label={OWNER_LABEL}" in _calls(fake_docker)


def test_reaper_runs_on_the_controller_only(monkeypatch: pytest.MonkeyPatch):
    """Neuter N7: drop the ``workerinput`` guard -> a worker reaps / cleans."""
    seen: list[str] = []
    monkeypatch.setattr(
        conftest, "_cleanup_neuter_test_evidence", lambda: seen.append("clean")
    )
    monkeypatch.setattr(
        conftest,
        "reap_dead_owner_containers",
        lambda: seen.append("reap") or ReapReport(0, 0, None, ()),
    )
    conftest.pytest_configure(types.SimpleNamespace(workerinput={"workerid": "gw0"}))  # type: ignore[arg-type]
    assert seen == []
    conftest.pytest_configure(types.SimpleNamespace())  # type: ignore[arg-type]
    assert seen == ["clean", "reap"]


def test_reaper_without_docker_is_a_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Neuter N8: let ``FileNotFoundError`` propagate."""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", hermetic_path(empty, inherit=False))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(_ephemeral_reaper, "read_proc_mounts", lambda: _UNRESTRICTED)

    report = reap_dead_owner_containers(emit=lambda _line: None)

    assert (report.reaped, report.kept) == (0, 0)
    assert report.skipped is not None and "no docker daemon" in report.skipped


def test_reaper_does_nothing_on_a_non_local_daemon(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
):
    """Neuter N14: delete the precondition check -> ``ps`` is called."""
    (fake_docker / "ps").write_text("")
    monkeypatch.setenv("DOCKER_HOST", "tcp://x:2375")
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert report.skipped is not None and "non-local daemon" in report.skipped
    assert not any(c.startswith("ps ") for c in _calls(fake_docker))
    assert len(report.lines) == 1

    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.setenv("FAKE_ENDPOINT", "tcp://x:2375")
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert report.skipped is not None and "non-local daemon" in report.skipped
    assert not any(c.startswith("ps ") for c in _calls(fake_docker))


@pytest.mark.parametrize("option", ["1", "2", "invisible", "noaccess", "ptraceable"])
def test_reaper_does_nothing_when_proc_is_mounted_with_hidepid(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch, option: str
):
    """Neuter N14 / N14b (match ``hidepid=2`` only)."""
    (fake_docker / "ps").write_text("")
    monkeypatch.setattr(
        _ephemeral_reaper,
        "read_proc_mounts",
        lambda: f"proc /proc proc rw,hidepid={option} 0 0\n",
    )
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert report.skipped is not None and "hidepid" in report.skipped
    assert not any(c.startswith("ps ") for c in _calls(fake_docker))


def test_reaper_does_nothing_when_proc_mounts_are_unreadable(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(_ephemeral_reaper, "read_proc_mounts", lambda: None)
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert report.skipped is not None
    assert not any(c.startswith("ps ") for c in _calls(fake_docker))


@pytest.mark.parametrize("unreadable", ["read_pidns", "read_boot_id"])
def test_reaper_does_nothing_when_its_own_identity_is_unreadable(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
):
    """C1. Neuter: fall through with a partial identity -> ``ps`` is called."""
    (fake_docker / "ps").write_text("")
    monkeypatch.setattr(_ephemeral_owner, unreadable, lambda: None)
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert (
        report.skipped is not None and "own boot_id or pid namespace" in report.skipped
    )
    assert _calls(fake_docker) == []


@pytest.mark.parametrize(
    "stderr",
    [
        "Error response from daemon: removal of container {c} is already in progress",
        "Error response from daemon: No such container: {c}",
    ],
    ids=["removal-in-progress", "no-such-container"],
)
def test_a_removal_lost_to_another_sessions_reaper_counts_as_removed(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch, stderr: str
):
    """Neuter: treat every non-zero ``rm`` as a failure -> kept, not reaped."""
    boot_id, pidns, _, start = _own_label().split(":")
    gone = int(Path("/proc/sys/kernel/pid_max").read_text()) + 1
    cid = "a" * 12
    (fake_docker / "ps").write_text(cid + "\n")
    _container(
        fake_docker, cid, "audittrace-dead-pg-1", f"{boot_id}:{pidns}:{gone}:{start}"
    )
    monkeypatch.setenv("FAKE_RM_ERR", stderr.format(c=cid))
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert (report.reaped, report.kept) == (1, 0)
    assert "removed concurrently" in "\n".join(report.lines)


def test_any_other_removal_failure_is_still_a_kept_container(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
):
    """Control: only the two "already gone" messages are forgiven."""
    boot_id, pidns, _, start = _own_label().split(":")
    gone = int(Path("/proc/sys/kernel/pid_max").read_text()) + 1
    cid = "b" * 12
    (fake_docker / "ps").write_text(cid + "\n")
    _container(
        fake_docker, cid, "audittrace-dead-pg-1", f"{boot_id}:{pidns}:{gone}:{start}"
    )
    monkeypatch.setenv("FAKE_RM_ERR", "Error response from daemon: permission denied")
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert (report.reaped, report.kept) == (0, 1)
    assert f"kept {cid[:12]} audittrace-dead-pg-1 rm failed" in "\n".join(report.lines)


def test_a_container_removed_between_listing_and_inspect_is_gone_not_kept(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = "c" * 12
    (fake_docker / "ps").write_text(cid + "\n")
    monkeypatch.setenv("FAKE_INSPECT_ERR", f"Error: No such object: {cid}")
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert (report.reaped, report.kept) == (0, 1), "an unrelated inspect failure"
    monkeypatch.setenv(
        "FAKE_INSPECT_ERR", f"Error response from daemon: No such container: {cid}"
    )
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert (report.reaped, report.kept) == (0, 0)
    assert f"gone {cid[:12]} removed by another session" in "\n".join(report.lines)


@requires_docker
def test_a_killed_runs_container_is_reaped_by_the_next_session_and_a_live_siblings_survives():
    """Real daemon. A child starts a labelled container and is SIGKILLed (no atexit);
    this process starts one too. Neuter N4 (drop the alive check) -> the sibling's
    container is removed and the last assert goes RED."""
    child_prefix = "audittrace-reapkill-pg-"
    code = (
        "import os, sys\n"
        "from tests._pg_ephemeral import start_ephemeral_postgres\n"
        f"url = start_ephemeral_postgres('{child_prefix}', 'reapkill_pw', 'reapkill')\n"
        "print(os.getpid(), url is not None, flush=True)\n"
        "sys.stdin.read()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    child_name = f"{child_prefix}{child.pid}"

    def present(name: str) -> bool:
        out = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"name=^{name}$"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return bool(out.split())

    try:
        assert child.stdout is not None
        pid_text, started = child.stdout.readline().split()
        assert started == "True" and int(pid_text) == child.pid
        os.kill(child.pid, signal.SIGKILL)
        child.wait()
        assert present(child_name), "the killed run left no container: vacuous test"

        with ephemeral_postgres(
            "audittrace-reapalive-pg-", "reapalive_pw", "reapalive"
        ):
            sibling = f"audittrace-reapalive-pg-{os.getpid()}"
            report = reap_dead_owner_containers(emit=lambda _line: None)

            # The OUTCOME, not this call's own removal count: any other session
            # reaps at start too, so another reaper may have removed the child's
            # container first. Either way it is gone and the live sibling is not.
            assert report.skipped is None, report.skipped
            assert not present(child_name)
            assert present(sibling)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        subprocess.run(["docker", "rm", "-fv", child_name], capture_output=True)


def test_reaper_does_nothing_when_a_stacked_proc_mount_carries_hidepid(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
):
    """B1 (review r1): unrestricted first /proc line, hidepid second -> skip."""
    (fake_docker / "ps").write_text("")
    monkeypatch.setattr(
        _ephemeral_reaper,
        "read_proc_mounts",
        lambda: (
            "proc /proc proc rw,relatime 0 0\n"
            "proc /proc proc rw,relatime,hidepid=invisible 0 0\n"
        ),
    )
    report = reap_dead_owner_containers(emit=lambda _line: None)
    assert report.skipped is not None and "hidepid" in report.skipped
    assert not any(c.startswith("ps ") for c in _calls(fake_docker))
