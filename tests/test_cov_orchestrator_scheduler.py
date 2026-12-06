"""The scheduler's clock (orchestrator/scheduler.py) on an in-memory pool: fire times later in the
same hour or day, a database that is down, start and stop, and a stop that cancels a running job.
"""

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

import pytest

from atlas.orchestrator.scheduler import Scheduler, Task, quiet_until

AT = datetime(2026, 10, 1, 12, 0, 30, tzinfo=UTC)


class Rows:
    def __init__(self, row):
        self.row = row

    async def fetchone(self):
        return self.row


class Connection:
    def __init__(self, pool):
        self.pool = pool

    async def execute(self, statement, params=None):
        self.pool.statements.append((statement.split("(", 1)[0], params))
        return Rows({"id": len(self.pool.statements)})


class Pool:
    """Records every statement; with `down`, every connection attempt fails as a lost database."""

    def __init__(self, *, down=False):
        self.down = down
        self.statements = []

    @contextlib.asynccontextmanager
    async def connection(self):
        if self.down:
            raise OSError("connection refused")
        yield Connection(self)

    transaction = connection


async def idle():
    return None


def test_fire_times_later_in_the_same_hour_and_day():
    assert Task("m", idle, at_minute=45).schedule(AT) == AT.replace(minute=45, second=0)
    assert Task("d", idle, at_utc_minute=13 * 60).schedule(AT) == datetime(
        2026, 10, 1, 13, tzinfo=UTC
    )
    # The exact fire time is already past: the next hour, the next day.
    on_time = AT.replace(second=0)
    assert Task("m", idle, at_minute=0).schedule(on_time) == on_time + timedelta(hours=1)
    assert Task("d", idle, at_utc_minute=12 * 60).schedule(on_time) == on_time + timedelta(days=1)
    # No interval: once a minute from now.
    assert Task("e", idle).schedule(AT) == AT + timedelta(minutes=1)


async def test_a_database_that_is_down_does_not_stop_the_clock(caplog):
    scheduler = Scheduler(Pool(down=True))
    calls = []

    async def job():
        calls.append(1)

    scheduler.add("tick", job, every_s=60)
    with caplog.at_level(logging.ERROR, logger="atlas.orchestrator.scheduler"):
        await scheduler._fire(scheduler.tasks["tick"])
    # The run could not be recorded, so the job did not run, and the task is free again.
    assert calls == []
    assert scheduler.tasks["tick"].running is False
    assert "could not record job tick" in caplog.text


async def test_start_is_idempotent_and_an_empty_clock_stops_cleanly():
    scheduler = Scheduler(Pool())
    scheduler.start()
    runner = scheduler._runner
    scheduler.start()
    assert scheduler._runner is runner
    await asyncio.sleep(0)
    await scheduler.stop()
    assert scheduler._runner is None and runner.cancelled()
    # Stopping a stopped clock is a no-op.
    await scheduler.stop()
    assert scheduler.upcoming() == []


async def test_stop_cancels_a_job_still_running():
    pool = Pool()
    scheduler = Scheduler(pool)
    started, outcome = asyncio.Event(), []

    async def slow():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    scheduler.add("slow", slow, every_s=0.01)
    scheduler.start()
    await asyncio.wait_for(started.wait(), 5)
    (entry,) = scheduler.upcoming()
    assert entry["job"] == "slow" and entry["running"] and entry["next_at"] is not None
    await scheduler.stop()
    assert outcome == ["cancelled"]
    await asyncio.sleep(0)  # the fired tasks' done callbacks
    assert scheduler._fired == set() and scheduler.tasks["slow"].running is False
    # The run was recorded as started; a cancelled run is never marked finished.
    assert pool.statements[0] == ("INSERT INTO job_runs", ("slow",))
    assert not any(s.startswith("UPDATE") for s, _ in pool.statements)


@pytest.mark.parametrize("stats", [None, {"skipped": 3}, {"skipped": ""}])
async def test_only_a_reason_string_marks_a_skip(stats):
    scheduler = Scheduler(Pool())

    async def job():
        return stats

    scheduler.add("plan", job)
    assert await scheduler.run_now("plan") == stats
    assert scheduler.tasks["plan"].last["status"] == "ok"


async def test_a_task_added_at_start_fires_as_soon_as_the_clock_starts():
    """DEAD-RUN-SWEEP-1: `dead_runs` runs at the orchestrator's start (after a reset), then on
    its own schedule; a task without `at_start` waits for its time."""
    pool = Pool()
    scheduler = Scheduler(pool)
    fired = asyncio.Event()

    async def sweep():
        fired.set()

    scheduler.add("sweep", sweep, at_minute=2, at_start=True)
    scheduler.add("later", idle, at_minute=2)
    scheduler.start()
    await asyncio.wait_for(fired.wait(), 5)
    await scheduler.stop()
    assert scheduler.tasks["sweep"].next_at.minute == 2
    assert ("INSERT INTO job_runs", ("later",)) not in pool.statements


def at(hour, minute, second=0, day=5):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


def test_the_quiet_window_runs_from_58_to_10_and_staggers_its_end():
    """HOURSTART-QUIET-1: a quiet job due in HH:58:00-HH:10:00 fires at HH:10:00 plus 20 s per
    place in the quiet order; outside the window, or not quiet, it fires as due."""
    assert quiet_until(at(23, 58), 0) == at(0, 10, 0, day=6)
    assert quiet_until(at(23, 59, 59), 1) == at(0, 10, 20, day=6)
    assert quiet_until(at(0, 9, 59), 2) == at(0, 10, 40)
    assert quiet_until(at(0, 0), 0) == at(0, 10)
    assert quiet_until(at(0, 10), 0) is None
    assert quiet_until(at(23, 57, 59), 0) is None
    assert quiet_until(at(23, 59), None) is None


async def test_a_quiet_job_due_at_59_fires_at_10_and_others_as_due(caplog):
    scheduler = Scheduler(Pool())
    calls = []

    def job(name):
        async def run():
            calls.append(name)

        return run

    for name, every in (("raw_upload", 300), ("reap", 60), ("offline", 15)):
        scheduler.add(name, job(name), every_s=every)
    scheduler.quiet("raw_upload", "reap")
    assert [scheduler.tasks[n].quiet for n in ("raw_upload", "reap", "offline")] == [0, 1, None]

    async def tick(now):
        for task in scheduler.tasks.values():
            task.next_at = task.next_at or now
        scheduler._tick(now)
        await asyncio.gather(*scheduler._fired)

    with caplog.at_level(logging.INFO, logger="atlas.orchestrator.scheduler"):
        await tick(at(23, 59))
        await tick(at(23, 59, 30))
    # Only the job that is not quiet ran; the quiet ones wait for the window's end, 20 s apart,
    # each logged once with the time it fires.
    assert calls == ["offline", "offline"]
    raw_upload, reap = scheduler.tasks["raw_upload"], scheduler.tasks["reap"]
    assert (raw_upload.next_at, reap.next_at) == (at(0, 10, 0, day=6), at(0, 10, 20, day=6))
    deferred = [r.getMessage() for r in caplog.records if "deferred" in r.getMessage()]
    assert deferred == [
        "job raw_upload deferred to 2026-12-06 00:10:00+00:00 (hour-start quiet window)",
        "job reap deferred to 2026-12-06 00:10:20+00:00 (hour-start quiet window)",
    ]
    calls.clear()
    await tick(at(0, 10, 0, day=6))
    assert "raw_upload" in calls and "reap" not in calls
    assert raw_upload.next_at == at(0, 15, 0, day=6)  # back on its own schedule
    await tick(at(0, 10, 20, day=6))
    assert calls.count("reap") == 1 and calls.count("raw_upload") == 1
    assert reap.next_at == at(0, 11, 20, day=6)


async def test_run_now_ignores_the_quiet_window():
    scheduler = Scheduler(Pool())

    async def job():
        return {"ran": True}

    scheduler.add("reap", job, every_s=60)
    scheduler.quiet("reap")
    assert await scheduler.run_now("reap") == {"ran": True}


async def test_running_names_the_jobs_running_now_for_the_loop_watch():
    scheduler, seen = Scheduler(Pool()), []

    async def plan():
        seen.append(set(scheduler.running))
        return None

    async def broken():
        seen.append(set(scheduler.running))
        raise ValueError("boom")

    scheduler.add("plan", plan, every_s=60)
    scheduler.add("broken", broken, every_s=60)
    await scheduler.run_now("plan")
    with contextlib.suppress(KeyError):  # the fake pool's rows lack the alerts' columns
        await scheduler.run_now("broken")
    assert seen == [{"plan"}, {"broken"}]
    assert scheduler.running == set()  # emptied after an ok run and after a failed one
