"""UPLOAD-PEAK-2 and -3: per-network admission of uploads, oldest batch first, and Retry-After.

An import holds its network's advisory lock (storage.NETWORK_LOCK) for its whole transaction,
so a network's imports run one after the other in the database. Before UPLOAD-PEAK-2, every
upload went straight to the executor: at an hour start a few busy networks' uploads, each
waiting there for its network's lock, held every import thread and a database session each, and
every other network's uploads waited behind them (4 Dec 2026). Now at most
`results.ingest_per_network` uploads of one network hold a slot at once; the others wait here,
in the event loop, which costs no thread and no session. One that has waited
`results.ingest_admission_seconds` is answered 503 ingest_busy.

UPLOAD-PEAK-3: on 5 Dec, 87 batches were refused in one hour start, some 15 to 19 times, each
refusal after its whole body was received. Now a node asks first (Expect: 100-continue) and the
upload is decided before its body (api._results): a free slot, or a queue short enough that the
expected wait is within the admission bound (`bound`), lets it in; otherwise it is refused at
once. A freed slot goes to the head of the network's queue: batches refused before, by their
first refusal, then first tries in arrival order, so a refused batch is not refused again and
again behind newer ones. A refusal's Retry-After is the expected wait for a slot: its queue
position over the limit, times the network's mean slot hold time (an EWMA), within 10-300 s and
jittered by a quarter.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import itertools
import logging
import math
import random
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

log = logging.getLogger(__name__)

RETRY_AFTER = 30  # seconds: the base Retry-After of a refusal outside the admission
JITTER = (0.75, 1.75)  # Retry-After is RETRY_AFTER times a factor in this range
QUEUE_JITTER = (0.75, 1.25)  # the queue-based Retry-After times a factor in this range
RETRY_BOUNDS = (10, 300)  # seconds: the shortest and longest queue-based Retry-After
HOLD_START = 30.0  # seconds: a network's mean slot hold time before its first measured one
HOLD_WEIGHT = 0.2  # the weight of the newest hold time in the network's mean
FORGET = 2 * 3600.0  # seconds a batch's first refusal is kept after it is stored or last refused
LOG_MINUTES = 12  # the hold times are logged once a minute in the first minutes of each hour


def retry_after() -> int:
    """Seconds a busy upload is told to wait: 22 to 52 (RETRY_AFTER 30)."""
    return round(RETRY_AFTER * random.uniform(*JITTER))


class Busy(Exception):
    """An upload refused a slot of its network; `retry_after` is when one is likely free."""

    def __init__(self, network: str, retry_after: int) -> None:
        super().__init__(network)
        self.retry_after = retry_after


@dataclass(order=True)
class _Waiter:
    key: tuple[int, float, int]  # (0, first refusal, arrival) retried; (1, 0, arrival) first try
    ready: asyncio.Future[None] = field(compare=False)


class Admission:
    """The slots held per network, and the uploads waiting for one. A waiter is handed a slot
    only when its own network frees one: networks never wait for each other here."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._running: dict[str, int] = {}
        self._queues: dict[str, list[_Waiter]] = {}  # sorted by key; only networks with waiters
        self._hold: dict[str, float] = {}  # network -> mean slot hold time (EWMA), seconds
        self._refused: dict[int, list[float]] = {}  # batch -> [first refusal, forgotten at]
        self._arrivals = itertools.count()
        self._clock = clock
        self._logged = -math.inf
        self.waiting = 0

    def running(self, network: str) -> int:
        return self._running.get(network, 0)

    def hold(self, network: str) -> float:
        return self._hold.get(network, HOLD_START)

    @contextlib.asynccontextmanager
    async def slot(
        self,
        network: str,
        limit: int,
        wait: float,
        batch_id: int | None = None,
        *,
        bound: float | None = None,
    ) -> AsyncIterator[None]:
        """Run the block holding one of at most `limit` slots of `network`; Busy after `wait`
        seconds without one, or at once when the expected wait is over `bound` seconds (None:
        always wait). Taking and giving back a slot never awaits, so a cancelled upload can
        never keep one."""
        waiter = _Waiter(self._key(batch_id), asyncio.get_running_loop().create_future())
        if self.running(network) >= limit or network in self._queues:
            self._admit_or_refuse(network, limit, waiter, bound, batch_id)
            await self._wait(network, limit, wait, waiter, batch_id)
        else:
            self._running[network] = self.running(network) + 1
        taken, held = self._clock(), None
        try:
            yield
            held = self._clock() - taken  # only a block that ended well is a measured hold
        finally:
            self._release(network, limit, held)

    def stored(self, batch_id: int) -> None:
        """A batch's run was imported: its first refusal is forgotten FORGET seconds from now."""
        if batch_id in self._refused:
            self._refused[batch_id][1] = self._clock() + FORGET

    def _key(self, batch_id: int | None) -> tuple[int, float, int]:
        first = self._refused.get(batch_id) if batch_id is not None else None
        arrival = next(self._arrivals)
        if first is None or first[1] <= self._clock():  # never refused, or forgotten
            return (1, 0.0, arrival)
        return (0, first[0], arrival)

    def _admit_or_refuse(
        self, network: str, limit: int, waiter: _Waiter, bound: float | None, batch_id: int | None
    ) -> None:
        """Queue `waiter` in its place, or Busy when its expected wait is over `bound`."""
        queue = self._queues.setdefault(network, [])
        if bound is not None and network in self._hold:  # no hold time measured: it waits
            if self._expected(network, limit, bisect.bisect(queue, waiter) + 1) > bound:
                if not queue:
                    del self._queues[network]
                raise self._busy(network, limit, batch_id)
        bisect.insort(queue, waiter)
        self._hand(network, limit)

    async def _wait(
        self, network: str, limit: int, wait: float, waiter: _Waiter, batch_id: int | None
    ) -> None:
        self.waiting += 1
        got = False
        try:
            await asyncio.wait({waiter.ready}, timeout=wait)
            got = waiter.ready.done()
        finally:
            self.waiting -= 1
            if not got:
                self._leave(network, limit, waiter)
        if not got:
            raise self._busy(network, limit, batch_id)

    def _leave(self, network: str, limit: int, waiter: _Waiter) -> None:
        """A waiter that timed out or was cancelled: out of the queue, or, when a slot was
        handed to it at that moment, the slot to the next one."""
        if waiter.ready.done():
            self._release(network, limit, None)
            return
        waiter.ready.cancel()
        queue = self._queues.get(network, [])
        if waiter in queue:
            queue.remove(waiter)
        if not queue:
            self._queues.pop(network, None)

    def _release(self, network: str, limit: int, held: float | None) -> None:
        self._running[network] -= 1
        if not self._running[network]:
            del self._running[network]
        if held is not None:
            old = self._hold.get(network)
            self._hold[network] = held if old is None else old + HOLD_WEIGHT * (held - old)
            self._log_holds()
        self._hand(network, limit)

    def _hand(self, network: str, limit: int) -> None:
        """Free slots to the head of the network's queue."""
        queue = self._queues.get(network)
        while queue and self.running(network) < limit:
            queue.pop(0).ready.set_result(None)
            self._running[network] = self.running(network) + 1
        if queue is not None and not queue:
            del self._queues[network]

    def _expected(self, network: str, limit: int, position: int) -> float:
        """Seconds until queue position `position` likely gets a slot: limit slots in turn."""
        return math.ceil(position / max(limit, 1)) * self.hold(network)

    def _busy(self, network: str, limit: int, batch_id: int | None) -> Busy:
        """The refusal, its batch's first refusal kept, with the Retry-After of the place a
        retry of it would take in the queue."""
        now = self._clock()
        self._refused = {b: t for b, t in self._refused.items() if t[1] > now}
        if batch_id is not None:
            self._refused.setdefault(batch_id, [now, 0.0])[1] = now + FORGET
        key = self._key(batch_id)
        position = sum(1 for w in self._queues.get(network, ()) if w.key < key) + 1
        seconds = self._expected(network, limit, position) * random.uniform(*QUEUE_JITTER)
        low, high = RETRY_BOUNDS
        return Busy(network, round(min(max(seconds, low), high)))

    def _log_holds(self) -> None:
        """Once a minute in the first LOG_MINUTES of each hour: the mean hold time per network,
        to see whether `results.ingest_per_network` still keeps the imports busy."""
        now = self._clock()
        if datetime.now(UTC).minute >= LOG_MINUTES or now - self._logged < 60:
            return
        self._logged = now
        holds = ", ".join(f"{n} {s:.1f}s" for n, s in sorted(self._hold.items()))
        log.info("upload slot hold time per network (mean): %s; %d waiting", holds, self.waiting)
