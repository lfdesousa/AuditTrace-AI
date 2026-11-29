"""The owner label of a throwaway container is an identity pin (PG-EPHEMERAL-ORPHANS R2').

``boot_id:pidns:pid:starttime`` -- a reused pid, another boot or another pid
namespace never reads as alive. Fake-free except T3, which needs a real daemon.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import _ephemeral_owner
from tests._ephemeral_owner import (
    OWNER_LABEL,
    Verdict,
    hidepid_active,
    owner_label_args,
    owner_label_value,
    owner_verdict,
    parse_starttime,
)
from tests._pg_ephemeral import ephemeral_postgres

REPO_ROOT = Path(__file__).resolve().parent.parent

_DOCKER = shutil.which("docker") is not None
if _DOCKER:
    try:
        subprocess.run(["docker", "info"], check=True, capture_output=True, timeout=10)
    except Exception:
        _DOCKER = False

requires_docker = pytest.mark.skipif(not _DOCKER, reason="docker unavailable")


def _own() -> tuple[str, str, str, str]:
    """This process's four label fields, read WITHOUT the helper under test."""
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    pidns = os.readlink("/proc/self/ns/pid").partition("[")[2].rstrip("]")
    pid = os.getpid()
    stat = Path(f"/proc/{pid}/stat").read_text()
    return boot_id, pidns, str(pid), stat.rsplit(")", 1)[1].split()[19]


def _verdict(label: str, **overrides: object) -> Verdict:
    boot_id, pidns, _, _ = _own()
    return owner_verdict(
        label,
        boot_id=str(overrides.pop("boot_id", boot_id)),
        pidns=str(overrides.pop("pidns", pidns)),
        **overrides,  # type: ignore[arg-type]
    )[0]


def test_parse_starttime_reads_field_22_after_the_last_paren():
    """Neuter N12: ``stat.split()[21]`` -> the comm with spaces and ``)`` reads 0."""
    stat = "2208553 (a) b (c 9) S 2208509 2208508 2208508 0 -1 4194560 100 0 0 0 1 2 0 0 20 0 1 0 3664802 1 2 3"
    assert parse_starttime(stat) == "3664802"
    assert stat.split()[21] != "3664802"


def test_own_label_value_has_the_four_fields_of_this_process():
    boot_id, pidns, pid, start = _own()
    assert owner_label_value() == f"{boot_id}:{pidns}:{pid}:{start}"


def test_owner_label_args_names_the_label_key():
    args = owner_label_args()
    assert args == ["--label", f"{OWNER_LABEL}={owner_label_value()}"]


def test_a_comm_with_a_paren_and_spaces_still_yields_the_true_starttime():
    """The child retitles its own comm; the label's starttime must still be the real
    field 22. Neuter N12 -> the label carries 0 and the equality below goes RED."""
    code = (
        "import sys\n"
        "open('/proc/self/comm', 'w').write('a) b (c 9')\n"
        "from tests._ephemeral_owner import owner_label_value\n"
        "print(owner_label_value(), flush=True)\n"
        "sys.stdin.read()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        label = child.stdout.readline().strip()
        stat = Path(f"/proc/{child.pid}/stat").read_text()
        assert "a) b (c 9" in stat, "the comm probe did not take effect"
        true_start = stat.rsplit(")", 1)[1].split()[19]
        assert label.split(":")[3] == true_start
        assert true_start != stat.split()[21]
        assert _verdict(label) is Verdict.ALIVE
    finally:
        child.kill()
        child.wait()


def test_the_verdict_needs_boot_id_pidns_pid_and_start_time():
    boot_id, pidns, pid, start = _own()
    own = f"{boot_id}:{pidns}:{pid}:{start}"
    gone = int(Path("/proc/sys/kernel/pid_max").read_text()) + 1

    assert _verdict(own) is Verdict.ALIVE
    # Neuter N3: compare the pid only -> a reused pid reads ALIVE.
    assert _verdict(f"{boot_id}:{pidns}:{pid}:{int(start) + 1}") is Verdict.DEAD
    assert _verdict(f"{boot_id}:{pidns}:{gone}:{start}") is Verdict.DEAD
    # Neuter N10: boot_id mismatch -> DEAD.
    assert _verdict(own, boot_id="0" * 8 + "-other") is Verdict.UNDECIDABLE
    # Neuter N11: pidns ignored.
    assert _verdict(own, pidns="1") is Verdict.UNDECIDABLE


@pytest.mark.parametrize(
    "template",
    [
        "{b}:{n}:{p}",
        "{b}:{n}:{p}:{s}:extra",
        "{b}:{n}:x:{s}",
        "{b}:x:{p}:{s}",
        "{b}:{n}:{p}:x",
        "",
        ":::",
    ],
)
def test_a_malformed_label_is_undecidable(template: str):
    boot_id, pidns, pid, start = _own()
    label = template.format(b=boot_id, n=pidns, p=pid, s=start)
    assert _verdict(label) is Verdict.UNDECIDABLE


def test_a_proc_permission_error_is_undecidable_never_dead():
    """Neuter N15: PermissionError treated as DEAD -> this goes RED."""
    boot_id, pidns, pid, start = _own()

    def denied(_pid: int) -> str:
        raise PermissionError("hidepid")

    assert (
        _verdict(f"{boot_id}:{pidns}:{pid}:{start}", read_stat=denied)
        is Verdict.UNDECIDABLE
    )


def test_a_zombie_owner_reads_alive():
    boot_id, pidns, pid, start = _own()
    zombie = f"{pid} (x) Z 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 {start} 1 2"
    assert (
        _verdict(f"{boot_id}:{pidns}:{pid}:{start}", read_stat=lambda _p: zombie)
        is Verdict.ALIVE
    )


@pytest.mark.parametrize(
    "option", ["1", "2", "invisible", "noaccess", "ptraceable", "0", "off"]
)
def test_hidepid_is_active_for_every_hidepid_value(option: str):
    """Neuter N14b: match only ``hidepid=2`` -> the other values go RED."""
    mounts = f"proc /proc proc rw,nosuid,hidepid={option},relatime 0 0\n"
    assert hidepid_active(mounts) is True


def test_hidepid_is_inactive_on_an_unrestricted_proc_and_closed_without_a_proc_line():
    assert hidepid_active("proc /proc proc rw,nosuid,nodev,noexec 0 0\n") is False
    assert hidepid_active("tmpfs /tmp tmpfs rw 0 0\n") is True


def test_no_label_at_all_when_an_identity_field_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
):
    """C1: never a partial label. Neuter N16: write the label with an empty field."""
    monkeypatch.setattr(_ephemeral_owner, "read_pidns", lambda: None)
    assert owner_label_value() is None
    assert owner_label_args() == []
    monkeypatch.undo()
    monkeypatch.setattr(_ephemeral_owner, "read_boot_id", lambda: None)
    assert owner_label_args() == []
    monkeypatch.undo()

    def unreadable(_pid: int) -> str:
        raise PermissionError("no stat")

    monkeypatch.setattr(_ephemeral_owner, "read_proc_stat", unreadable)
    assert owner_label_args() == []


@requires_docker
def test_ephemeral_container_carries_the_owner_label_and_is_gone_on_exit():
    """Real daemon. Neuter N2: drop the owner ``--label`` args -> the inspect is empty;
    drop the ``finally`` removal -> the container survives the ``with``."""
    prefix = "audittrace-ownerlabel-pg-"
    name = f"{prefix}{os.getpid()}"
    boot_id, pidns, pid, start = _own()
    with ephemeral_postgres(prefix, "ownerlabel_pw", "ownerlabel"):
        label = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                '{{index .Config.Labels "' + OWNER_LABEL + '"}}',
                name,
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert label == f"{boot_id}:{pidns}:{pid}:{start}"
    left = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"name=^{name}$"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    if left:  # remove only what THIS test created, then fail
        subprocess.run(["docker", "rm", "-fv", *left], capture_output=True)
    assert left == []


_STACKED_UNRESTRICTED_FIRST = (
    "proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\n"
    "tmpfs /tmp tmpfs rw 0 0\n"
    "proc /proc proc rw,relatime,hidepid=invisible 0 0\n"
)


def test_hidepid_is_active_when_a_later_stacked_proc_mount_carries_it():
    """B1 (review r1): the effective procfs is the LAST mount on /proc. An
    unrestricted first line must not hide a later ``hidepid`` line.

    Neuter: return on the first ``/proc`` line only -> RED."""
    assert hidepid_active(_STACKED_UNRESTRICTED_FIRST) is True


def test_hidepid_is_active_when_the_first_stacked_proc_mount_carries_it():
    mounts = "proc /proc proc rw,hidepid=2 0 0\nproc /proc proc rw,relatime 0 0\n"
    assert hidepid_active(mounts) is True


def test_hidepid_is_inactive_when_every_stacked_proc_mount_is_unrestricted():
    mounts = "proc /proc proc rw,nosuid 0 0\nproc /proc proc rw,relatime 0 0\n"
    assert hidepid_active(mounts) is False
