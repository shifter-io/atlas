"""POOL-WAIT-LOG-1: the upload CPU pool's minute stats line gives the queue wait (submit to
start, max and p95), and one "upload CPU pool hour start HH:00" line at HH:15 sums up HH:00 to
HH:15 (tasks, the longest queue, max and p95 wait, the longest run, refusals, respawns), so
raising the workers is judged on wait, not on queue length alone."""

import asyncio
import logging
from datetime import UTC, datetime

import pytest
from aiohttp import web

from atlas.enrichment import SharedEnricher
from atlas.orchestrator import cpu_pool, pulse_enrich
from atlas.orchestrator.app import use_upload_cpu_pool
from atlas.orchestrator.cpu_pool import CPU_POOL_KEY, CpuPool, PoolBusy, use_cpu_pool

LOGGER = "atlas.orchestrator.cpu_pool"


class Clock:
    """The pool's fake monotonic clock: it moves only when a fake run takes its 1 s."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def fake(monkeypatch):
    """A pool of one worker whose runs each take 1 s of the fake clock once `go` is set, with no
    worker process; the pool and `go`."""
    clock, go = Clock(), asyncio.Event()
    monkeypatch.setattr(cpu_pool, "time", clock)
    pool = CpuPool(1, None)

    async def run(key, function, args):
        await go.wait()
        clock.now += 1.0

    monkeypatch.setattr(pool, "_run", run)
    yield pool, go
    pool.close()


async def queued(pool, go, tasks):
    """`tasks` calls queued at once on the one worker: they wait 0, 1, ... tasks - 1 s."""
    go.clear()
    calls = [asyncio.ensure_future(pool.call(None, None)) for _ in range(tasks)]
    await asyncio.sleep(0)  # each call queued at 0 s, the first one running
    go.set()
    await asyncio.gather(*calls)


def lines(caplog, start):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(start)]


def at(hour, minute, second=1):
    """A report's time: the reporter runs 1 s past each clock minute."""
    return datetime(2026, 12, 9, hour, minute, second, tzinfo=UTC)


async def test_the_minute_line_gives_the_queue_wait_max_and_p95(fake, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    pool, go = fake
    await queued(pool, go, 20)  # waits 0 to 19 s: p95 by nearest rank is the 19th, 18 s
    pool.report()
    assert lines(caplog, "upload CPU pool, last minute") == [
        "upload CPU pool, last minute: 20 runs, mean 1.00 s, max 1.00 s, max 19 waiting, "
        "wait max 19.00 s, p95 18.00 s, 0 refused busy, 0 respawns, 0 failed (died, timed out or "
        "out of memory)"
    ]
    assert pool._waits == []  # the next minute starts empty


async def test_the_hour_start_line_sums_hh00_to_hh15_once(fake, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger=LOGGER)
    pool, go = fake
    await queued(pool, go, 3)
    pool.report(at(10, 59))  # the minute 10:58: before the window
    await queued(pool, go, 20)
    pool.report(at(11, 1))  # 11:00
    pool.report(at(11, 10))  # a minute without work counts too, as nothing
    monkeypatch.setattr(cpu_pool, "QUEUE_WAIT_S", 0.01)
    go.clear()
    held = asyncio.ensure_future(pool.call(None, None))
    await asyncio.sleep(0)
    with pytest.raises(PoolBusy):
        await pool.call(None, None)
    go.set()
    await held
    pool._started.value = 3  # 2 respawns past the one worker's start
    pool.report(at(11, 14))  # 11:13
    assert lines(caplog, "upload CPU pool hour start") == []
    pool.report(at(11, 15))  # 11:14, the window's last minute: the line, at HH:15
    await queued(pool, go, 30)
    pool.report(at(11, 16))  # 11:15: after the window
    pool.report(at(12, 20))  # no minute of 12:00-12:15 reported: no line for it
    assert lines(caplog, "upload CPU pool hour start") == [
        "upload CPU pool hour start 11:00: 21 tasks, max 19 waiting, wait max 19.00 s, p95 "
        "18.00 s, max run 1.00 s, 1 refused busy, 2 respawns"
    ]
    caplog.clear()
    await queued(pool, go, 2)
    pool.report(at(13, 3))  # 13:02
    pool.report(at(13, 16, 30))  # a late report, past 13:14: the line still comes, once
    pool.report(at(13, 17))
    assert lines(caplog, "upload CPU pool hour start") == [
        "upload CPU pool hour start 13:00: 2 tasks, max 1 waiting, wait max 1.00 s, p95 1.00 s, "
        "max run 1.00 s, 0 refused busy, 0 respawns"
    ]


async def test_no_line_without_the_pool_and_the_reporter_passes_utc(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.INFO, logger=LOGGER)
    app = web.Application()
    app[pulse_enrich.ENRICHER_KEY] = SharedEnricher(tmp_path / "manager.mmdb")
    monkeypatch.setenv(cpu_pool.WORKERS_ENV, "0")
    use_upload_cpu_pool(app)
    assert CPU_POOL_KEY not in app  # no pool, so no reporter and no stats or hour start line
    assert lines(caplog, "upload CPU pool") == []
    monkeypatch.setattr(cpu_pool, "STATS_S", 0.05)  # its first report about 1 s from now
    reported, nows = asyncio.Event(), []
    pool_app = web.Application()
    pool = use_cpu_pool(pool_app, 1, None)
    monkeypatch.setattr(pool, "warm", lambda: None)  # no worker process
    monkeypatch.setattr(pool, "report", lambda now=None: nows.append(now) or reported.set())
    for start in pool_app.on_startup:
        await start(pool_app)
    await asyncio.wait_for(reported.wait(), 5)
    for stop in pool_app.on_cleanup:
        await stop(pool_app)
    assert nows[0].tzinfo is UTC
