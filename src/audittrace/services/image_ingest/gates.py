"""One intake gate per running loop (a semaphore is bound to the loop it waits on)."""

from __future__ import annotations

import asyncio
import weakref

from audittrace.services.image_ingest.intake_gate import IntakeGate

_GATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, IntakeGate] = (
    weakref.WeakKeyDictionary()
)


def intake_gate(limit: int) -> IntakeGate:
    """The gate of the running loop."""
    loop = asyncio.get_running_loop()
    if loop not in _GATES:
        _GATES[loop] = IntakeGate(limit)
    return _GATES[loop]


def waiting_now() -> int:
    """Callers waiting for a place, over every gate."""
    return sum(gate.waiting for gate in list(_GATES.values()))
