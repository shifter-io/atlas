"""PROC-OFFLOAD-1: a pulse upload's DB-IP re-enrichment runs in a small process pool.

On 6 Dec 2026, 02:08-02:09, one executor thread ran Python at 96-100 % CPU for about 16 s and
the event loop, waiting for the GIL, stalled for 52 s. No thread can fix that: every thread of
the process shares one GIL. So the CPU-bound part of an upload, the manager's DB-IP lookup and
rewrite of each exit IP (enrichment.SharedEnricher.reenrich, PULSE-ENRICH-1), runs in worker
processes: a ProcessPoolExecutor using spawn, ATLAS_UPLOAD_CPU_WORKERS processes (default
max(2, CPUs / 4)), each opening the DB-IP file once (its initializer) and none a database
connection. The import stays in threads: it mostly waits on the database, which releases the
GIL. LOOP-IO-1: an upload's whole preparation (upload_prep.prepare: a small body written and
hashed, extracted, its summary checked, re-enriched) is one call, so its tar and JSON work
leaves the orchestrator's threads too.

Only plain values (a run directory's path, an upload_prep.Job) go in and a plain dict comes
out; the run's own errors (Unavailable, ValueError, OSError ...) come back as they are and take
today's branches. The pool never wedges an upload:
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

CPU-POOL-LOG-1: each worker logs its start (a "respawn" past the first `workers` starts), the
upload's PoolBusy branch logs the refusal, and a stats line comes once a minute with work in it.
POOL-WAIT-LOG-1: that line also gives the queue wait, submit to start (max, p95: the 20-s bound
depends on it), and at HH:15 one "upload CPU pool hour start HH:00" line sums up HH:00-HH:15.

POOL-DATA-MAX-1: DATA_MAX comes from measured use, not a guess: on 9 Dec 2026 a production
worker's VmData (what RLIMIT_DATA counts; the DB-IP file is a shared file mapping it does not
count) peaked at 45-50 MiB. The cap is 1 GiB, not that x 2: a worker that parses an upload's
summary.json (LOOP-IO-1) then has 5-6 x the largest real one's (6.3 MB) room; extraction and
re-enrichment stream, and the lookup cache stays near 130 MB. DATA_MAX_ENV (MiB, 512 to 2048)
overrides it; a value outside is refused with one error line.
Each worker gets the cap through its initializer (a spawned worker imports this module anew).
At start, allowed_workers keeps the memory rule, N x cap + RESERVE (3.5 GiB) within the unit's
MemoryMax (its cgroup's memory.max, else 12 GiB): a larger N is lowered with one warning, to 0
(no pool) when not one worker fits. With 12 GiB and 1 GiB that allows N <= 8.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import tempfile
import time
import weakref
from collections import Counter
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiohttp import web

from ..enrichment import SharedEnricher, Unavailable
from . import upload_prep

log = logging.getLogger(__name__)

WORKERS_ENV = "ATLAS_UPLOAD_CPU_WORKERS"
PREP_ENV = "ATLAS_UPLOAD_PREP_POOL"  # 1: the pool prepares whole uploads (LOOP-IO-1); 0 default
QUEUE_WAIT_S = 20.0  # the longest wait for a free worker: well inside the node's 60-s timeout
RUN_TIMEOUT_S = 600.0  # one run's longest time in a worker; past it the worker is killed
FORGET_S = 2 * 3600.0  # a batch's failed call is remembered this long
TASKS_PER_CHILD = 200  # runs per worker process before a fresh one replaces it
DATA_MAX_ENV = "ATLAS_UPLOAD_CPU_DATA_MAX"  # MiB, within DATA_MAX_RANGE_MIB; unset: DATA_MAX
DATA_MAX = 1 << 30  # bytes of private memory per worker (RLIMIT_DATA): POOL-DATA-MAX-1
DATA_MAX_RANGE_MIB = (512, 2048)
RESERVE = 7 << 29  # 3.5 GiB of the unit's MemoryMax kept for the main process and the rest
MEMORY_MAX = 12 << 30  # the unit's MemoryMax when its cgroup does not give one
CGROUP_FILE, CGROUP_ROOT = Path("/proc/self/cgroup"), Path("/sys/fs/cgroup")
STOP_GRACE_S = 5.0  # at stop, the time workers get to finish before they are killed
STATS_S = 60.0  # the stats line's period
HOUR_START_MIN = 15  # the hour start's line covers HH:00 to this minute (POOL-WAIT-LOG-1)

_enricher: SharedEnricher | None = None  # this worker process's own (_start_worker)


class PoolBusy(Exception):
    """No worker became free within QUEUE_WAIT_S; its text gives the calls then queued."""


class PoolFailed(Exception):
    """A call's worker hung past RUN_TIMEOUT_S or died; `repeated` when the same key's call
    failed so before (within FORGET_S); `out_of_memory` when its run hit the worker's cap
    (DATA_MAX), which a whole upload's preparation answers on a thread (PREP-POOL-OOM-1)."""

    def __init__(self, reason: str, repeated: bool = False, out_of_memory: bool = False):
        super().__init__(reason)
        self.repeated, self.out_of_memory = repeated, out_of_memory


def default_workers() -> int:
    return max(2, (os.cpu_count() or 1) // 4)


def data_max() -> int:
    """Each worker's memory cap in bytes: DATA_MAX_ENV (MiB) when set within
    DATA_MAX_RANGE_MIB, else DATA_MAX; a value outside it, or not a number, is refused with an
    error line and DATA_MAX kept."""
    value = os.environ.get(DATA_MAX_ENV, "").strip()
    if not value:
        return DATA_MAX
    low, high = DATA_MAX_RANGE_MIB
    if value.isascii() and value.isdigit() and low <= int(value) <= high:
        return int(value) << 20
    log.error(
        "%s=%r refused: a whole number of MiB from %d to %d; the default %d MiB is kept",
        DATA_MAX_ENV, value, low, high, DATA_MAX >> 20,
    )  # fmt: skip
    return DATA_MAX


def memory_max() -> tuple[int, str]:
    """The unit's MemoryMax in bytes, from this process's cgroup (v2) when it has one, else
    MEMORY_MAX (also for "max": the rule never assumes more than 12 GiB); and its source."""
    try:
        lines = CGROUP_FILE.read_text().splitlines()
        group = next(line[3:] for line in lines if line.startswith("0::"))
        value = (CGROUP_ROOT / group.lstrip("/") / "memory.max").read_text().strip()
        return int(value), "its cgroup"
    except (OSError, StopIteration, ValueError):
        return MEMORY_MAX, "default"


def allowed_workers(wanted: int, cap: int) -> int:
    """The memory rule: the largest N up to `wanted` with N x cap + RESERVE within the unit's
    MemoryMax (0 when none fits: the pool is off); one warning when it is fewer than wanted."""
    limit, source = memory_max()
    workers = max(0, min(wanted, (limit - RESERVE) // cap))
    if workers < wanted:
        log.warning(
            "upload CPU workers: %d, not %d: %d x %d MiB + %.1f GiB must stay within MemoryMax"
            " %d MiB (%s)",
            workers, wanted, wanted, cap >> 20, RESERVE / (1 << 30), limit >> 20, source,
        )  # fmt: skip
    return workers


def _start_worker(
    mmdb: str | None, workers: int = 0, started: Any = None, cap: int = DATA_MAX
) -> None:
    """A worker's initializer: its memory cap (`cap` bytes), its DB-IP file opened once and its
    start line (`started`: the pool's shared count of worker starts). A file that cannot be
    opened now is tried again by each run (Unavailable there, as before)."""
    global _enricher
    _limit_memory(cap)
    opened = "not opened"
    if mmdb:
        _enricher = SharedEnricher(mmdb)
        try:
            _enricher.open()
            opened = "opened"
        except Unavailable:
            pass
    if not logging.getLogger().handlers:  # a spawned worker: to stderr, as the service's
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
        )
    count = 0
    if started is not None:
        with started.get_lock():
            started.value += 1
            count = started.value
    kind = "respawn" if count > workers else "start"
    log.info(
        "upload CPU worker %s: pid %d of %d workers, DB-IP %s", kind, os.getpid(), workers, opened
    )


def _limit_memory(cap: int) -> None:
    try:
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_DATA)
        limit = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    except (ImportError, AttributeError, ValueError, OSError):  # a system without the limit
        pass


def _reenrich(directory: str) -> dict[str, Any]:
    """In a worker: SharedEnricher.reenrich with the worker's own reader."""
    if _enricher is None:
        raise Unavailable("no DB-IP file")
    return _enricher.reenrich(directory)


def _prepare(job: upload_prep.Job) -> dict[str, Any]:
    """In a worker: a whole upload's preparation (LOOP-IO-1) with the worker's own reader."""
    return upload_prep.prepare(job, _enricher)


def _ready() -> None:
    """In a worker: nothing; submitted at start so the workers spawn before the first upload."""


class CpuPool:
    """The process pool and its guards. Calls are made from the event loop."""

    def __init__(
        self, workers: int, mmdb: str | Path | None, prepares: bool = False, cap: int = DATA_MAX
    ):
        self.workers, self.mmdb = workers, str(mmdb) if mmdb else None
        self.prepares = prepares  # whole uploads (upload_prep.prepare), else re-enrichment only
        self.cap = cap  # each worker's RLIMIT_DATA in bytes
        self._slots = asyncio.Semaphore(workers)  # a call that holds one starts at once
        self._failed: dict[Any, float] = {}  # key -> monotonic time of its call's failure
        self._killed: weakref.WeakSet[ProcessPoolExecutor] = weakref.WeakSet()
        self._started = multiprocessing.get_context("spawn").Value("i", 0)  # worker starts
        self._stats: Counter[str] = Counter()  # this minute's, for report()
        self._waits: list[float] = []  # this minute's queue waits of started calls, in s
        self._hours: dict[datetime, tuple[Counter[str], list[float]]] = {}  # HH:00 -> its start's
        self._waiting, self._seen = 0, workers  # calls queued now; worker starts reported
        self._executor, self._closed = self._new(), False

    def _new(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            self.workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_start_worker,
            initargs=(self.mmdb, self.workers, self._started, self.cap),
            max_tasks_per_child=TASKS_PER_CHILD,
        )

    def warm(self) -> None:
        """Start the workers now (each submit with none idle spawns one)."""
        for _ in range(self.workers):
            self._executor.submit(_ready)

    async def reenrich(self, directory: str | Path, key: Any = None) -> dict[str, Any]:
        return await self.call(key, _reenrich, str(directory))

    async def prepare(self, job: upload_prep.Job, key: Any = None) -> dict[str, Any]:
        return await self.call(key, _prepare, job)

    async def call(self, key: Any, function: Any, *args: Any) -> Any:
        """function(*args) in a worker; `key` (a batch id) names the call for repeated
        failures."""
        if self._closed:
            raise PoolFailed("the pool is stopped")
        waits, queued = int(self._slots.locked()), time.monotonic()
        self._waiting += waits
        self._stats["max_waiting"] = max(self._stats["max_waiting"], self._waiting)
        try:
            async with asyncio.timeout(QUEUE_WAIT_S):
                await self._slots.acquire()
        except TimeoutError:
            self._stats["busy"] += 1
            raise PoolBusy(f"refused after {QUEUE_WAIT_S:g} s, {self._waiting} waiting") from None
        finally:
            self._waiting -= waits
        began = time.monotonic()
        self._waits.append(began - queued)
        try:
            return await self._run(key, function, args)
        finally:
            self._slots.release()
            took, stats = time.monotonic() - began, self._stats
            stats.update(runs=1, run_s=took)
            stats["max_s"] = max(stats["max_s"], took)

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
            raise self._failure(key, "it ran out of memory", out_of_memory=True) from None
        except asyncio.CancelledError:
            if _cancelling() or future is None or not future.cancelled():
                raise
            raise PoolFailed("its run was cancelled with the workers") from None

    def _failure(self, key: Any, reason: str, out_of_memory: bool = False) -> PoolFailed:
        self._stats["failed"] += 1
        now = time.monotonic()
        self._failed = {k: at for k, at in self._failed.items() if now - at < FORGET_S}
        repeated = key is not None and key in self._failed
        if key is not None:
            self._failed[key] = now
        return PoolFailed(reason, repeated=repeated, out_of_memory=out_of_memory)

    def forget(self, key: Any) -> None:
        """Forget `key`'s failed call: its next failure is a first one (PREP-POOL-OOM-1)."""
        self._failed.pop(key, None)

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

    def report(self, now: datetime | None = None) -> None:
        """Log the stats line of the minute just ended if the pool had work in it; respawns
        without work wait for the next line. With `now` (UTC, just after the minute ended), the
        minute also counts for its hour start's line (POOL-WAIT-LOG-1)."""
        stats, self._stats, started = self._stats, Counter(), self._started.value
        waits, self._waits = self._waits, []
        if stats["runs"] or stats["busy"]:  # a failed call is a run too
            stats["respawns"], self._seen = max(0, started - self._seen), max(self._seen, started)
            stats["mean_s"] = stats["run_s"] / max(stats["runs"], 1)
            stats["wait_max"], stats["wait_p95"] = max(waits, default=0.0), _p95(waits)
            log.info(
                "upload CPU pool, last minute: %(runs)d runs, mean %(mean_s).2f s, max %(max_s).2f"
                " s, max %(max_waiting)d waiting, wait max %(wait_max).2f s, p95 %(wait_p95).2f s,"
                " %(busy)d refused busy, %(respawns)d respawns, %(failed)d failed (died, timed out"
                " or out of memory)",
                stats,
            )
        if now is not None:
            self._hour_start(now - timedelta(seconds=STATS_S / 2), stats, waits)

    def _hour_start(self, ended: datetime, stats: Counter[str], waits: list[float]) -> None:
        """Count the minute just ended (`ended` is in it) for its hour start, HH:00 to
        HH:HOUR_START_MIN, and log an hour start's line once its last minute is counted (at
        HH:15) or past (a late report)."""
        minute = ended.replace(second=0, microsecond=0)
        if minute.minute < HOUR_START_MIN:
            totals, all_waits = self._hours.setdefault(minute.replace(minute=0), (Counter(), []))
            totals.update(runs=stats["runs"], busy=stats["busy"], respawns=stats["respawns"])
            for name in ("max_waiting", "max_s"):
                totals[name] = max(totals[name], stats[name])
            all_waits.extend(waits)
        last = timedelta(minutes=HOUR_START_MIN - 1)
        for start in [hour for hour in self._hours if minute >= hour + last]:
            totals, all_waits = self._hours.pop(start)
            log.info(
                "upload CPU pool hour start %s: %d tasks, max %d waiting, wait max %.2f s, p95 "
                "%.2f s, max run %.2f s, %d refused busy, %d respawns",
                start.strftime("%H:00"), totals["runs"], totals["max_waiting"],
                max(all_waits, default=0.0), _p95(all_waits), totals["max_s"], totals["busy"],
                totals["respawns"],
            )  # fmt: skip

    def close(self) -> None:
        """Cancel the queued calls, give the running ones STOP_GRACE_S, then kill them."""
        self._closed = True
        _stop(self._executor, STOP_GRACE_S)


def _p95(values: list[float]) -> float:
    """The 95th percentile by nearest rank (0 for none)."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * 95 // 100) - 1)] if ordered else 0.0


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


def preparing(app: web.Application) -> CpuPool | None:
    """The app's CPU pool when it prepares whole uploads (ATLAS_UPLOAD_PREP_POOL=1), else None."""
    pool = app.get(CPU_POOL_KEY)
    return pool if pool is not None and pool.prepares else None


def use_cpu_pool(
    app: web.Application,
    workers: int,
    mmdb: str | Path | None,
    prepares: bool = False,
    cap: int = DATA_MAX,
) -> CpuPool:
    """The app's pulse uploads re-enrich in `workers` processes, each capped at `cap` bytes,
    from its start to its cleanup; with `prepares` (ATLAS_UPLOAD_PREP_POOL=1) each upload's
    whole preparation runs there."""
    pool = app[CPU_POOL_KEY] = CpuPool(workers, mmdb, prepares, cap)
    tempfile.gettempdir()  # found now: an upload's folder name then makes no system call
    log.info(
        "upload CPU workers: %d, memory cap %d MiB each (%s); whole uploads prepared there: %s"
        " (%s)",
        workers, cap >> 20, DATA_MAX_ENV, "on" if prepares else "off", PREP_ENV,
    )  # fmt: skip

    reporters: list[asyncio.Task] = []

    async def report() -> None:
        while True:  # 1 s past each clock minute: an hour start's minutes are whole ones
            await asyncio.sleep(STATS_S + 1 - time.time() % STATS_S)
            pool.report(datetime.now(UTC))

    async def start(_: web.Application) -> None:
        pool.warm()
        reporters.append(asyncio.create_task(report()))

    async def stop(_: web.Application) -> None:
        for reporter in reporters:
            reporter.cancel()
        await asyncio.to_thread(pool.close)

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return pool
