"""Session-start reaper for throwaway containers whose owner died.

Label-only, lock-free (PG-EPHEMERAL-ORPHANS R3'/R3''). It lists only containers
carrying ``audittrace.ephemeral.owner``, judges each from the label with
``tests._ephemeral_owner.owner_verdict`` and ``docker rm -fv`` ONLY the DEAD ones,
by container id. It never sees an unlabelled container (someone else's, the
neuter pool's, ``audittrace-test-pg``, Langfuse, the legacy orphans) and acts only
on a local unix-socket daemon with an unrestricted ``/proc``; otherwise it prints
one line saying why and returns.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

from tests._ephemeral_owner import (
    OWNER_LABEL,
    Verdict,
    hidepid_active,
    own_identity,
    owner_verdict,
    read_proc_mounts,
)

logger = logging.getLogger(__name__)

_TIMEOUT_S = 20


@dataclass(frozen=True)
class ReapReport:
    reaped: int
    kept: int
    skipped: str | None
    lines: tuple[str, ...]


def _run(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run one docker command; ``None`` when docker is missing or hangs."""
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _skip_reason() -> str | None:
    """The first unmet precondition, or ``None`` when the reaper may act."""
    if own_identity() is None:
        return "skipped: cannot read own boot_id or pid namespace"
    mounts = read_proc_mounts()
    if mounts is None or hidepid_active(mounts):
        return "skipped: /proc is restricted (hidepid) or unreadable"
    host = os.environ.get("DOCKER_HOST", "")
    if host and not host.startswith("unix://"):
        return "skipped: non-local daemon (DOCKER_HOST)"
    info = _run(["docker", "info"])
    if info is None or info.returncode != 0:
        return "skipped: no docker daemon"
    context = _run(["docker", "context", "inspect", "-f", "{{.Endpoints.docker.Host}}"])
    if (
        context is None
        or context.returncode != 0
        or not context.stdout.strip().startswith("unix://")
    ):
        return "skipped: non-local daemon (context endpoint)"
    return None


def reap_dead_owner_containers(
    emit: Callable[[str], None] | None = None,
) -> ReapReport:
    """Remove the throwaway containers whose owner process is provably gone."""
    out = emit or (lambda line: print(line, file=sys.stderr))
    lines: list[str] = []

    def say(line: str) -> None:
        lines.append(line)
        out(line)

    reason = _skip_reason()
    if reason is not None:
        say(f"ephemeral reaper {reason}")
        return ReapReport(0, 0, reason, tuple(lines))

    identity = own_identity()
    assert identity is not None  # _skip_reason proved it
    boot_id, pidns = identity
    listing = _run(["docker", "ps", "-aq", "--filter", f"label={OWNER_LABEL}"])
    if listing is None or listing.returncode != 0:
        reason = "skipped: docker ps failed"
        say(f"ephemeral reaper {reason}")
        return ReapReport(0, 0, reason, tuple(lines))

    reaped = kept = 0
    for cid in listing.stdout.split():
        info = _run(
            [
                "docker",
                "inspect",
                "-f",
                '{{.Name}} {{index .Config.Labels "' + OWNER_LABEL + '"}}',
                cid,
            ]
        )
        if info is None or info.returncode != 0:
            say(f"kept {cid[:12]} ? inspect failed")
            kept += 1
            continue
        name, _, label = info.stdout.strip().partition(" ")
        name = name.lstrip("/")
        if not label or label == "<no value>":
            say(f"kept {cid[:12]} {name} no owner label")
            kept += 1
            continue
        verdict, why = owner_verdict(label, boot_id=boot_id, pidns=pidns)
        if verdict is not Verdict.DEAD:
            say(f"kept {cid[:12]} {name} {why}")
            kept += 1
            continue
        removal = _run(["docker", "rm", "-fv", cid])
        if removal is None or removal.returncode != 0:
            say(f"kept {cid[:12]} {name} rm failed")
            kept += 1
            continue
        say(f"reaped {cid[:12]} {name} owner={label}")
        reaped += 1
    return ReapReport(reaped, kept, None, tuple(lines))
