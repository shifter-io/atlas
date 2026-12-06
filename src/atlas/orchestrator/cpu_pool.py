"""PROC-OFFLOAD-1: a pulse upload's DB-IP re-enrichment runs in a small process pool.

On 6 Dec 2026, 02:08-02:09, one executor thread ran Python at 96-100 % CPU for about 16 s and
the event loop, waiting for the GIL, stalled for 52 s. No thread can fix that: every thread of
the process shares one GIL. So the CPU-bound part of an upload, the manager's DB-IP lookup and
rewrite of each exit IP (enrichment.SharedEnricher.reenrich, PULSE-ENRICH-1), runs in worker
processes: a ProcessPoolExecutor using spawn, ATLAS_UPLOAD_CPU_WORKERS processes (default
max(2, CPUs / 4)), each opening the DB-IP file once (its initializer) and none a database
connection. Extraction and the import stay in threads: they mostly wait on zlib and the
database, which release the GIL.

Only a run directory's path goes in and a plain dict comes out; the run's own errors
(Unavailable, ValueError, OSError ...) come back as they are and take today's branches. The pool
never wedges an upload:
- a call waits at most QUEUE_WAIT_S for a free worker, else PoolBusy (the upload's 503
  ingest_busy, which the node retries);
- a call running past RUN_TIMEOUT_S, one whose worker died or one that ran out of the memory
  cap is PoolFailed: for the first two the workers are killed and new ones start; the upload
  answers 503, and a batch whose call failed so before within FORGET_S is
  PoolFailed(repeated=True), which the upload refuses (422, a failed run) rather than retrying
  it for ever. The other runs a timeout's kill stops are not counted; when a worker dies, every
  run in flight then is (which run killed it cannot be told), so a batch is refused only when
  that happens to it twice;
- each worker's private memory is capped at DATA_MAX (RLIMIT_DATA, where the system has it) and
  a worker is replaced after TASKS_PER_CHILD runs;
- the app's cleanup stops the pool: queued calls cancelled, workers given STOP_GRACE_S, then
  killed.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import time
import weakref
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

from aiohttp import web

from ..enrichment import SharedEnricher, Unavailable

log = logging.getLogger(__name__)

WORKERS_ENV = "ATLAS_UPLOAD_CPU_WORKERS"
QUEUE_WAIT_S = 20.0  # the longest wait for a free worker: well inside the node's 60-s timeout
RUN_TIMEOUT_S = 600.0  # one run's longest time in a worker; past it the worker is killed
FORGET_S = 2 * 3600.0  # a batch's failed call is remembered this long
TASKS_PER_CHILD = 200  # runs per worker process before a fresh one replaces it
DATA_MAX = 2 << 30  # bytes of private memory per worker (RLIMIT_DATA)
STOP_GRACE_S = 5.0  # at stop, the time workers get to finish before they are killed

_enricher: SharedEnricher | None = None  # this worker process's own (_start_worker)


class PoolBusy(Exception):
    """No worker became free within QUEUE_WAIT_S."""


class PoolFailed(Exception):
    """A call's worker hung past RUN_TIMEOUT_S or died; `repeated` when the same key's call
    failed so before (within FORGET_S)."""

    def __init__(self, reason: str, repeated: bool = False):
        super().__init__(reason)
        self.repeated = repeated


def default_workers() -> int:
    return max(2, (os.cpu_count() or 1) // 4)


def _start_worker(mmdb: str | None) -> None:
    """A worker's initializer: its memory cap, and its DB-IP file opened once. A file that
    cannot be opened now is tried again by each run (Unavailable there, as before)."""
    global _enricher
    _limit_memory()
    if mmdb:
        _enricher = SharedEnricher(mmdb)
        try:
            _enricher.open()
        except Unavailable:
            pass


def _limit_memory() -> None:
    try:
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_DATA)
        limit = DATA_MAX if hard == resource.RLIM_INFINITY else min(DATA_MAX, hard)
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    except (ImportError, AttributeError, ValueError, OSError):  # a system without the limit
        pass


def _reenrich(directory: str) -> dict[str, Any]:
    """In a worker: SharedEnricher.reenrich with the worker's own reader."""
    if _enricher is None:
        raise Unavailable("no DB-IP file")
    return _enricher.reenrich(directory)


def _ready() -> None:
    """In a worker: nothing; submitted at start so the workers spawn before the first upload."""


class CpuPool:
    """The process pool and its guards. Calls are made from the event loop."""

    def __init__(self, workers: int, mmdb: str | Path | None):
        self.workers, self.mmdb = workers, str(mmdb) if mmdb else None
        self._slots = asyncio.Semaphore(workers)  # a call that holds one starts at once
        self._failed: dict[Any, float] = {}  # key -> monotonic time of its call's failure
        self._killed: weakref.WeakSet[ProcessPoolExecutor] = weakref.WeakSet()
        self._executor, self._closed = self._new(), False

    def _new(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            self.workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_start_worker,
            initargs=(self.mmdb,),
            max_tasks_per_child=TASKS_PER_CHILD,
        )

    def warm(self) -> None:
        """Start the workers now (each submit with none idle spawns one)."""
        for _ in range(self.workers):
            self._executor.submit(_ready)

    async def reenrich(self, directory: str | Path, key: Any = None) -> dict[str, Any]:
        return await self.call(key, _reenrich, str(directory))

    async def call(self, key: Any, function: Any, *args: Any) -> Any:
        """function(*args) in a worker; `key` (a batch id) names the call for repeated
        failures."""
        if self._closed:
            raise PoolFailed("the pool is stopped")
        try:
            async with asyncio.timeout(QUEUE_WAIT_S):
                await self._slots.acquire()
        except TimeoutError:
            raise PoolBusy(f"no worker free within {QUEUE_WAIT_S:g} s") from None
        try:
            return await self._run(key, function, args)
        finally:
            self._slots.release()

    async def _run(self, key: Any, function: Any, args: tuple[Any, ...]) -> Any:
        executor, deadline = self._executor, asyncio.timeout(RUN_TIMEOUT_S)
        future: Future | None = None
        try:
            future = executor.submit(function, *args)
            async with deadline:
                return await asyncio.wrap_future(future)
        except BrokenProcessPool:
            if executor in self._killed:  # stopped for another call's timeout, not this one's
                raise PoolFailed("its worker was stopped for another run") from None
            self._renew(executor, "a worker died")
            raise self._failure(key, "its worker died") from None
        except TimeoutError:
            if not deadline.expired():  # the run's own TimeoutError, as it raised it
                raise
            self._renew(executor, f"a run took over {RUN_TIMEOUT_S:g} s", killed=True)
            raise self._failure(key, f"it ran over {RUN_TIMEOUT_S:g} s") from None
        except MemoryError:  # the worker's cap (DATA_MAX); the worker itself goes on
            raise self._failure(key, "it ran out of memory") from None
        except asyncio.CancelledError:
            if _cancelling() or future is None or not future.cancelled():
                raise
            raise PoolFailed("its run was cancelled with the workers") from None

    def _failure(self, key: Any, reason: str) -> PoolFailed:
        now = time.monotonic()
        self._failed = {k: at for k, at in self._failed.items() if now - at < FORGET_S}
        repeated = key is not None and key in self._failed
        if key is not None:
            self._failed[key] = now
        return PoolFailed(reason, repeated=repeated)

    def _renew(self, executor: ProcessPoolExecutor, reason: str, killed: bool = False) -> None:
        """Replace `executor` (once, however many calls saw it fail) and kill its workers;
        `killed`: for one call's timeout, so the others it ran are not that batch's failure."""
        if executor is not self._executor or self._closed:
            return
        log.error("upload CPU pool: %s; its workers are killed and new ones start", reason)
        if killed:
            self._killed.add(executor)
        self._executor = self._new()
        _stop(executor, 0.0)
        self.warm()

    def close(self) -> None:
        """Cancel the queued calls, give the running ones STOP_GRACE_S, then kill them."""
        self._closed = True
        _stop(self._executor, STOP_GRACE_S)


def _cancelling() -> bool:
    """Whether the running task itself is being cancelled (not only a future it awaited)."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _stop(executor: ProcessPoolExecutor, grace: float) -> None:
    processes = list((getattr(executor, "_processes", None) or {}).values())
    executor.shutdown(wait=False, cancel_futures=True)
    deadline = time.monotonic() + grace
    for process in processes:
        process.join(max(0.0, deadline - time.monotonic()))
        if process.is_alive():
            process.kill()


CPU_POOL_KEY: web.AppKey[CpuPool] = web.AppKey("cpu_pool", CpuPool)


def use_cpu_pool(app: web.Application, workers: int, mmdb: str | Path | None) -> CpuPool:
    """The app's pulse uploads re-enrich in `workers` processes from its start to its cleanup."""
    pool = app[CPU_POOL_KEY] = CpuPool(workers, mmdb)
    log.info("upload CPU workers: %d", workers)

    async def start(_: web.Application) -> None:
        pool.warm()

    async def stop(_: web.Application) -> None:
        await asyncio.to_thread(pool.close)

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return pool
