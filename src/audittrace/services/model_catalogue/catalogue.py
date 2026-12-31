"""The catalogue in force: a thin layer over the shipped runtime-config reader.

Rules (ADDENDUM-3 section 2 and spec-gate r2 B1/S1):

* ONE task owned by the application lifespan checks the store every
  ``model_catalogue_refresh_seconds``, with or without traffic
  (:meth:`ModelCatalogue.running`). Requests only read the held state.
* Every store read of a check ends within HALF that interval (operator, 2026-12-31): a
  read that passes this deadline is abandoned and counts as failed. The client underneath
  gives up too (:func:`audittrace.services.runtime_config.store.bounded`), so the
  abandoned worker thread ends; its result is never used. The stale limit is at least
  three intervals, so one failed check followed by a good one never reaches it.
* A store that cannot be reached, or hangs, never changes what is offered: the last state
  in force (document or seed) is kept. The stale limit
  ``model_catalogue_max_stale_seconds`` counts only while
  checks fail or hang, so a healthy store never leads to "unavailable" through age.
* Before the first successful check the seed is in force (``seed_cold_start``), with no
  limit. A document that was READ and is not valid is unavailable, also with a seed.
* Only a request that finds nothing held waits, at most
  ``model_catalogue_cold_wait_seconds``, for the ONE shared check. A caller that leaves never cancels it.
* A successful admin write updates the held state of this replica before it is answered
  (:meth:`ModelCatalogue.apply_written`); a check that began before the write is dropped.

The refresh interval, the stale limit, the cold-start wait and the size cap of a write are
fields of the request-limits runtime policy (:mod:`audittrace.services.request_limits`).
Each check reads that policy beside the catalogue, so a change applies from the next cycle.

The reader is not changed: this layer asks it on every tick (``refresh_s=0``) and reads
its outcome as "the check succeeded" or "the check failed".
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from opentelemetry import trace

from audittrace import telemetry
from audittrace.config import get_settings
from audittrace.services.model_catalogue.ids import MAX_ID_CHARS, is_text
from audittrace.services.model_catalogue.schema import (
    SCHEMA,
    Catalogue,
    seed_catalogue,
)
from audittrace.services.request_limits import policy as request_limits
from audittrace.services.request_limits.schema import BOUNDS
from audittrace.services.runtime_config import outcomes, store
from audittrace.services.runtime_config.reader import RuntimeConfigReader
from audittrace.services.runtime_config.snapshot import ConfigSnapshot

logger = logging.getLogger(__name__)
#: The check runs outside any request: its span gives its log lines a trace id.
tracer = trace.get_tracer(__name__)

BUCKET_KEY = "policy/models/catalogue.json"
#: The most a stored document may be: the upper bound of the policy's write cap. The reader
#: keeps it, so lowering the cap never takes a document already in force out of service.
READ_MAX_BYTES = BOUNDS["model_catalogue_max_bytes"][1]

SOURCE_OBJECT = "object"
SOURCE_SEED = "seed"
SOURCE_COLD_START = "seed_cold_start"
SOURCE_NONE = "none"

#: Module seams: a test replaces them instead of waiting.
clock: Callable[[], float] = time.monotonic
sleep = asyncio.sleep
wait = asyncio.wait
deadline = asyncio.timeout

_TASK_NAME = "model-catalogue-refresh"


@dataclass(frozen=True)
class CatalogueState:
    """What is in force: ``catalogue`` is None when nothing may be offered."""

    source: str
    outcome: str
    catalogue: Catalogue | None
    sha256: str | None = None


@dataclass(frozen=True)
class Offer:
    """The verdict on one requested model: exactly one of the three is true."""

    model: str | None = None  # offered: the id to forward
    refused: str | None = None  # not offered: the cut text to name
    unavailable: str | None = None  # no catalogue: the cut text of the request


def shown_model(model: object) -> str:
    """The requested model as it is written and echoed: a string as it is, else its JSON
    text; control characters and lone surrogates replaced; cut to ``MAX_ID_CHARS``."""
    if model is None:
        return ""
    text = model if isinstance(model, str) else json.dumps(model)
    return "".join(c if is_text(c) else "\ufffd" for c in text[:MAX_ID_CHARS])


def _deadline_s() -> float:
    """How long one store read may take: half the refresh interval in force."""
    return request_limits.in_force().model_catalogue_refresh_seconds / 2


async def _within_deadline[T](
    read: Callable[[], Awaitable[T]], key: str, seconds: float
) -> T:
    """``read`` of the object ``key``, or ``TimeoutError`` once ``seconds`` have passed.

    Each socket operation of the store gets half of it, so a silent store is reported by
    the reader itself; the deadline covers what is left (a lock, several operations)."""
    try:
        with store.bounded(seconds / 2):
            async with deadline(seconds):
                return await read()
    except TimeoutError:
        logger.warning(
            "model catalogue store read passed its deadline",
            extra={
                "config_key": key,
                "deadline_s": seconds,
                "trace_id": telemetry.current_trace_id_hex(),
            },
        )
        raise


async def _read_limits(seconds: float) -> None:
    """This cycle's limits; when the read fails, the last limits in force stay."""
    try:
        await _within_deadline(
            request_limits.current, request_limits.POLICY_KEY, seconds
        )
    except TimeoutError:
        pass  # logged above
    except Exception:  # noqa: BLE001 - a defect must not end the refresh loop
        logger.exception("request limits policy read failed unexpectedly")


class ModelCatalogue:
    """One per process. Built over ONE reader; ``seed`` is asked when it is needed."""

    def __init__(
        self,
        reader: RuntimeConfigReader[Catalogue],
        seed: Callable[[], Catalogue | None],
    ) -> None:
        self.reader = reader
        self._seed = seed
        self._generation = 0
        self.reset()

    def reset(self) -> None:
        """Forget everything read so far (tests, and nothing else)."""
        self._held: CatalogueState | None = None
        self._ok_at: float | None = None
        self._failed = False
        self._flight: asyncio.Task[None] | None = None
        self._flight_at = 0.0
        self.reader.reset()

    @property
    def held(self) -> CatalogueState | None:
        return self._held

    # ── the one shared check ────────────────────────────────────────────

    def _start_check(self) -> asyncio.Task[None]:
        flight = self._flight
        if (
            flight is None
            or flight.done()
            or flight.get_loop() is not asyncio.get_running_loop()
        ):
            flight = asyncio.create_task(self._check_once(), name=_TASK_NAME)
            self._flight, self._flight_at = flight, clock()
        return flight

    async def check(self) -> None:
        """Start (or join) the one check and wait for it; cancelling the caller never
        cancels the check."""
        await asyncio.wait({self._start_check()})

    async def _check_once(self) -> None:
        with tracer.start_as_current_span("model_catalogue.check"):
            generation = self._generation
            seconds = _deadline_s()
            # side by side: a silent policy object never takes the catalogue's time
            _, snapshot = await asyncio.gather(
                _read_limits(seconds),
                self._read(self.reader.current, seconds),
            )
            self._record(generation, snapshot)

    async def _read(
        self,
        read: Callable[[], Awaitable[ConfigSnapshot[Catalogue]]],
        seconds: float,
    ) -> ConfigSnapshot[Catalogue]:
        """One catalogue read under the deadline; late or broken is ``unreadable``."""
        try:
            return await _within_deadline(read, BUCKET_KEY, seconds)
        except TimeoutError:
            pass  # logged above
        except Exception:  # noqa: BLE001 - a defect must not end the refresh loop
            logger.exception("model catalogue check failed unexpectedly")
        return ConfigSnapshot[Catalogue](outcomes.UNREADABLE, None, None, None)

    def _record(self, generation: int, snapshot: ConfigSnapshot[Catalogue]) -> None:
        if generation != self._generation:
            return  # an admin write happened while checking: its state is newer
        failed = (
            snapshot.outcome in (outcomes.UNREADABLE, outcomes.STALE)
            or snapshot.served_from_cache
        )
        self._failed = failed
        if failed:
            logger.warning(
                "model catalogue store check failed",
                extra={"held_source": self._held.source if self._held else None},
            )
            if self._held is None:
                self._held = self._cold_start(snapshot.outcome)
            return
        self._ok_at = clock()
        self._held = self._state_of(snapshot)

    def _state_of(self, snapshot: ConfigSnapshot[Catalogue]) -> CatalogueState:
        if snapshot.outcome == outcomes.VALID and snapshot.value is not None:
            return CatalogueState(
                SOURCE_OBJECT, snapshot.outcome, snapshot.value, snapshot.sha256
            )
        if snapshot.outcome == outcomes.MISSING:
            seed = self._seed()
            source = SOURCE_SEED if seed else SOURCE_NONE
            return CatalogueState(source, snapshot.outcome, seed)
        return CatalogueState(SOURCE_NONE, snapshot.outcome, None, snapshot.sha256)

    async def stored(self, *, seeded: bool) -> CatalogueState:
        """What the STORE holds now, for the audit row of a write (operator, 2026-12-30:
        fresh read on every admin policy PUT). Never the held state, which is not changed:
        a store that does not answer gives ``unreadable`` and no hash, after the check's
        deadline at most (a wait behind a running check included). ``seeded`` False
        (switched off): no seed stands in for a missing object."""
        snapshot = await self._read(self.reader.stored, _deadline_s())
        if snapshot.outcome == outcomes.STALE:  # the reader's word for a long outage
            snapshot = ConfigSnapshot[Catalogue](outcomes.UNREADABLE, None, None, None)
        state = self._state_of(snapshot)
        if not seeded and state.source == SOURCE_SEED:
            return CatalogueState(SOURCE_NONE, state.outcome, None)
        return state

    def _cold_start(self, outcome: str) -> CatalogueState:
        seed = self._seed()
        return CatalogueState(SOURCE_COLD_START if seed else SOURCE_NONE, outcome, seed)

    # ── the readers of the held state ───────────────────────────────────

    async def view(self) -> CatalogueState:
        """The state in force. Waits for the store only when nothing is held yet."""
        if self._held is None:
            cold_wait = request_limits.in_force().model_catalogue_cold_wait_seconds
            await wait({self._start_check()}, timeout=cold_wait)
        held = self._held
        if held is None:
            logger.warning("model catalogue not read yet; the process-start rule holds")
            return self._cold_start(outcomes.UNREADABLE)
        if self._expired():
            return CatalogueState(SOURCE_NONE, outcomes.STALE, None)
        return held

    def _expired(self) -> bool:
        limits = request_limits.in_force()
        flight = self._flight
        hanging = (
            flight is not None
            and not flight.done()
            and clock() - self._flight_at > limits.model_catalogue_cold_wait_seconds
        )
        return (
            (self._failed or hanging)
            and self._ok_at is not None
            and clock() - self._ok_at > limits.model_catalogue_max_stale_seconds
        )

    def dialect_of(self, model: str) -> str | None:
        """The tool-call dialect of ``model`` in the held state; None when nothing may be
        offered. Absent, null or "" is the default entry. No I/O."""
        held = self._held
        if held is None or held.catalogue is None or self._expired():
            return None
        if model is None or model == "":
            model = held.catalogue.default_id
        return held.catalogue.dialect_of(model)

    async def offer(self, model: object) -> Offer:
        """Absent, null or "" takes the default; an enabled id passes; all else is refused."""
        state = await self.view()
        if state.catalogue is None:
            return Offer(unavailable=shown_model(model))
        if model is None or model == "":
            return Offer(model=state.catalogue.default_id)
        if isinstance(model, str) and state.catalogue.offers(model):
            return Offer(model=model)
        return Offer(refused=shown_model(model))

    def apply_written(self, catalogue: Catalogue, sha256: str) -> None:
        """This process just wrote ``catalogue``: it is in force here at once."""
        self._generation += 1
        self._held = CatalogueState(SOURCE_OBJECT, outcomes.VALID, catalogue, sha256)
        self._ok_at = clock()
        self._failed = False
        self.reader.reset()

    # ── the lifespan task ───────────────────────────────────────────────

    async def _refresh_forever(self) -> None:
        while True:
            await self.check()
            await sleep(request_limits.in_force().model_catalogue_refresh_seconds)

    async def _stop(self, loop_task: asyncio.Task[None]) -> None:
        tasks = {loop_task}
        if self._flight is not None and not self._flight.done():
            tasks.add(self._flight)
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Refresh at the policy's interval for the life of the application."""
        async with contextlib.AsyncExitStack() as stack:
            loop_task = asyncio.create_task(
                self._refresh_forever(), name=f"{_TASK_NAME}-loop"
            )
            stack.push_async_callback(self._stop, loop_task)
            yield


def new_catalogue(seed: Callable[[], Catalogue | None]) -> ModelCatalogue:
    reader: RuntimeConfigReader[Catalogue] = RuntimeConfigReader(
        BUCKET_KEY, SCHEMA, max_bytes=READ_MAX_BYTES, refresh_s=0, max_stale_s=0
    )
    return ModelCatalogue(reader, seed)


def _settings_seed() -> Catalogue | None:
    return seed_catalogue(get_settings().model_catalogue_seed)


#: The one catalogue of this process (PYTHON-ENGINEERING section 2).
CATALOGUE = new_catalogue(_settings_seed)
