"""UPLOAD-PEAK-2: per-network admission of upload imports, and the jittered Retry-After.

An import holds its network's advisory lock (storage.NETWORK_LOCK) for its whole transaction,
so a network's imports run one after the other in the database. Before this, every upload went
straight to the executor: at an hour start a few busy networks' uploads, each waiting there for
its network's lock, held every import thread and a database session each, and every other
network's uploads waited behind them (4 Dec 2026). Now at most `results.ingest_per_network`
imports of one network are in the executor at once; the others wait here, in the event loop,
which costs no thread and no session. One that has waited `results.ingest_admission_seconds`
is answered 503 ingest_busy, and so is every other busy upload, with a Retry-After spread
around RETRY_AFTER so the refused nodes do not all come back at the same moment.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import AsyncIterator

RETRY_AFTER = 30
JITTER = (0.75, 1.75)  # Retry-After is RETRY_AFTER times a factor in this range


def retry_after() -> int:
    """Seconds a busy upload is told to wait: 22 to 52 (RETRY_AFTER 30)."""
    return round(RETRY_AFTER * random.uniform(*JITTER))


class Busy(Exception):
    """An import that waited its whole admission bound without a slot of its network."""


class Admission:
    """The imports running per network, and the uploads waiting for a slot. A waiter wakes only
    when its own network frees one: networks never wait for each other here."""

    def __init__(self) -> None:
        self._running: dict[str, int] = {}
        self._freed: dict[str, asyncio.Event] = {}  # only networks with uploads waiting
        self.waiting = 0

    def running(self, network: str) -> int:
        return self._running.get(network, 0)

    @contextlib.asynccontextmanager
    async def slot(self, network: str, limit: int, wait: float) -> AsyncIterator[None]:
        """Run the block as one of at most `limit` imports of `network`; Busy after `wait`
        seconds without a slot. Taking and giving back a slot never awaits, so a cancelled
        upload can never keep one."""
        if self.running(network) >= limit:
            await self._wait(network, limit, wait)
        self._running[network] = self.running(network) + 1
        try:
            yield
        finally:
            self._running[network] -= 1
            if not self._running[network]:
                del self._running[network]
            freed = self._freed.pop(network, None)
            if freed is not None:
                freed.set()  # every waiter checks again; one that timed out takes nothing

    async def _wait(self, network: str, limit: int, wait: float) -> None:
        self.waiting += 1
        try:
            async with asyncio.timeout(wait):
                while self.running(network) >= limit:
                    await self._freed.setdefault(network, asyncio.Event()).wait()
        except TimeoutError:
            raise Busy(network) from None
        finally:
            self.waiting -= 1
