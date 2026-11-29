"""Who owns a throwaway container: an identity pin, not a pid.

Every ephemeral container the suite starts carries
``audittrace.ephemeral.owner=<boot_id>:<pidns>:<pid>:<starttime>`` (PG-EPHEMERAL-ORPHANS
R2'). A later session reads that label and decides, per container, whether the
process that started it is still the same live process (``ALIVE``), provably gone
(``DEAD``) or cannot be judged (``UNDECIDABLE``). Only ``DEAD`` is ever removed.

Prefixed with ``_`` so pytest never collects it. Everything that reads ``/proc``
takes the reader as an argument so the tests can inject a failure.
"""

from __future__ import annotations

import enum
import os
from collections.abc import Callable
from pathlib import Path

OWNER_LABEL = "audittrace.ephemeral.owner"
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_SELF_PIDNS = Path("/proc/self/ns/pid")
_MOUNTS = Path("/proc/mounts")


class Verdict(enum.Enum):
    ALIVE = "alive"
    DEAD = "dead"
    UNDECIDABLE = "undecidable"


def parse_starttime(stat_text: str) -> str:
    """Field 22 of ``/proc/<pid>/stat``, parsed after the LAST ``)``.

    ``comm`` (field 2) may hold spaces and ``)``; after the closing paren the
    fields restart at 3 (``state``), so field 22 is index 19 of what follows.
    """
    return stat_text.rsplit(")", 1)[1].split()[19]


def read_proc_stat(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text()


def read_boot_id() -> str | None:
    try:
        value = _BOOT_ID.read_text().strip()
    except OSError:
        return None
    return value or None


def read_pidns() -> str | None:
    """Inode digits of ``readlink /proc/self/ns/pid`` (``pid:[4026531836]``)."""
    try:
        target = os.readlink(_SELF_PIDNS)
    except OSError:
        return None
    digits = target.partition("[")[2].rstrip("]")
    return digits if digits.isdigit() else None


def own_identity() -> tuple[str, str] | None:
    """``(boot_id, pidns)`` of this process, or ``None`` when either is unreadable."""
    boot_id, pidns = read_boot_id(), read_pidns()
    if boot_id is None or pidns is None:
        return None
    return boot_id, pidns


def owner_label_value() -> str | None:
    """The four-field label of THIS process, or ``None`` (never a partial one)."""
    identity = own_identity()
    if identity is None:
        return None
    pid = os.getpid()
    try:
        starttime = parse_starttime(read_proc_stat(pid))
    except (OSError, IndexError):
        return None
    return f"{identity[0]}:{identity[1]}:{pid}:{starttime}"


def owner_label_args() -> list[str]:
    """``--label`` args naming this process as the owner; ``[]`` when it cannot
    be built whole (a container without the label is only ever removed by hand)."""
    value = owner_label_value()
    return ["--label", f"{OWNER_LABEL}={value}"] if value else []


def owner_verdict(
    label: str,
    *,
    boot_id: str,
    pidns: str,
    read_stat: Callable[[int], str] = read_proc_stat,
) -> tuple[Verdict, str]:
    """Judge one owner label from this process's own ``(boot_id, pidns)``."""
    fields = label.split(":")
    if len(fields) != 4:
        return Verdict.UNDECIDABLE, "malformed owner label"
    label_boot, label_pidns, label_pid, label_start = fields
    if not (label_pid.isdigit() and label_start.isdigit() and label_pidns.isdigit()):
        return Verdict.UNDECIDABLE, "malformed owner label"
    if label_boot != boot_id:
        return Verdict.UNDECIDABLE, "other boot"
    if label_pidns != pidns:
        return Verdict.UNDECIDABLE, "other pid namespace"
    try:
        live_start = parse_starttime(read_stat(int(label_pid)))
    except FileNotFoundError:
        return Verdict.DEAD, "owner process gone"
    except (OSError, IndexError):
        return Verdict.UNDECIDABLE, "owner process unreadable"
    if live_start == label_start:
        return Verdict.ALIVE, "owner alive"
    return Verdict.DEAD, "pid reused by another process"


def hidepid_active(mounts_text: str) -> bool:
    """True when ANY procfs mounted on ``/proc`` carries ``hidepid=`` (any value),
    or no ``/proc`` mount line is found (fail closed: a hidden pid reads ENOENT,
    i.e. DEAD).

    ``/proc`` can be mounted more than once (systemd ``ProtectProc=``, a container
    runtime, ``mount -t proc -o hidepid=... proc /proc``), and ``/proc/mounts``
    lists the shadowed original first. Reading only the first line would call a
    restricted ``/proc`` unrestricted, so every line counts: the effective mount
    is among them, and one ``hidepid`` anywhere is enough to refuse."""
    proc_lines = [
        parts
        for parts in (line.split() for line in mounts_text.splitlines())
        if len(parts) >= 4 and parts[1] == "/proc" and parts[2] == "proc"
    ]
    if not proc_lines:
        return True
    return any(
        opt.startswith("hidepid=")
        for parts in proc_lines
        for opt in parts[3].split(",")
    )


def read_proc_mounts() -> str | None:
    try:
        return _MOUNTS.read_text()
    except OSError:
        return None
