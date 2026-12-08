"""LOOP-IO-1 proof, not a test: `atlas orchestrator` with a probe in its own event loop, for
tests/upload_burst.py --probe (the code served may be another tree's, through PYTHONPATH).

    python tests/loop_probe_server.py orchestrator --host ... (the same arguments)

While it serves, a task in the loop sleeps 10 ms at a time (PROC-OFFLOAD-1's probe: its longest
overshoot is the loop's longest pause), every run_in_executor call (asyncio.to_thread and the
import threads go through it) is counted by its function's name, and an audit hook counts the
filesystem calls made on the loop thread itself; the upload CPU pool's tasks are counted and
timed (from a free worker to the answer), with its longest queue, each call's wait for a free
worker (the call to its submit: max and p99) and its PoolBusy refusals. At
the stop it logs one line, `LOOP-PROBE {json}`, which upload_burst.py reads from its log.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import sys
import threading
import time
from collections import Counter

from atlas.cli import main
from atlas.orchestrator import app as orchestrator_app
from atlas.orchestrator import cpu_pool

FILESYSTEM = ("open", "os.mkdir", "os.rmdir", "os.remove", "os.scandir", "os.rename")
found: dict = {"pauses_over_100ms": 0, "pauses_over_1s": 0, "longest_pause_ms": 0.0}
hops: Counter[str] = Counter()
loop_fs: Counter[str] = Counter()
loop_thread: list[int] = []
pools: set = set()
pool: dict = {"tasks": Counter(), "run_s": 0.0, "max_run_s": 0.0, "max_waiting": 0, "busy": 0}
waits: list[float] = []  # each call's wait for a free worker (the call to its submit), seconds
called: contextvars.ContextVar[float] = contextvars.ContextVar("called")


def named(function) -> str:
    while isinstance(function, functools.partial):
        function = function.func
    return getattr(function, "__qualname__", None) or type(function).__name__


def audit(event: str, _args) -> None:
    if event in FILESYSTEM and loop_thread and threading.get_ident() == loop_thread[0]:
        loop_fs[event] += 1


async def probe() -> None:
    while True:
        began = time.perf_counter()
        await asyncio.sleep(0.01)
        pause = time.perf_counter() - began - 0.01
        found["longest_pause_ms"] = max(found["longest_pause_ms"], round(pause * 1000, 1))
        found["pauses_over_100ms"] += pause > 0.1
        found["pauses_over_1s"] += pause > 1
        for each in pools:  # the calls queued for a worker now
            pool["max_waiting"] = max(pool["max_waiting"], each._waiting)


def counting(run_in_executor):
    def counted(self, executor, function, *args):
        hops[named(function)] += 1
        return run_in_executor(self, executor, function, *args)

    return counted


def pool_calls(call):
    async def counted(self, key, function, *args):
        pools.add(self)
        called.set(time.monotonic())
        try:
            return await call(self, key, function, *args)
        except cpu_pool.PoolBusy:
            pool["busy"] += 1
            waits.append(time.monotonic() - called.get())
            raise

    return counted


def pool_runs(run):
    async def timed(self, key, function, args):
        began = time.monotonic()
        waits.append(began - called.get(began))
        try:
            return await run(self, key, function, args)
        finally:
            took = time.monotonic() - began
            pool["tasks"][named(function)] += 1
            pool["run_s"] += took
            pool["max_run_s"] = max(pool["max_run_s"], took)

    return timed


def pool_report() -> dict:
    tasks = sum(pool["tasks"].values())
    mean = round(pool["run_s"] / tasks, 3) if tasks else None
    ordered = sorted(waits)
    wait = {"max_queue_wait_s": round(ordered[-1], 3) if ordered else None}
    wait["p99_queue_wait_s"] = (
        round(ordered[int(0.99 * (len(ordered) - 1))], 3) if ordered else None
    )
    return (
        {"tasks": dict(pool["tasks"]), "mean_run_s": mean}
        | wait
        | {
            k: round(pool[k], 3) if isinstance(pool[k], float) else pool[k]
            for k in ("max_run_s", "max_waiting", "busy")
        }
    )


def probed(until_signal):
    async def serve(*args, **kwargs):
        loop_thread.append(threading.get_ident())
        task = asyncio.create_task(probe())
        try:
            return await until_signal(*args, **kwargs)
        finally:
            task.cancel()
            report = found | {"executor_calls": dict(hops.most_common())}
            report["loop_thread_fs_calls"] = dict(loop_fs)
            report["cpu_pool"] = pool_report()
            logging.getLogger("loop_probe").info("LOOP-PROBE %s", json.dumps(report))

    return serve


if __name__ == "__main__":
    asyncio.BaseEventLoop.run_in_executor = counting(asyncio.BaseEventLoop.run_in_executor)
    orchestrator_app.until_signal = probed(orchestrator_app.until_signal)
    cpu_pool.CpuPool.call = pool_calls(cpu_pool.CpuPool.call)
    cpu_pool.CpuPool._run = pool_runs(cpu_pool.CpuPool._run)
    sys.addaudithook(audit)
    raise SystemExit(main(sys.argv[1:]))
