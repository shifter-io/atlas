"""LOOP-WATCH-1: the watchdog thread (orchestrator/loopwatch.py) logs the loop thread's stack when
the event loop stalls, one INFO when it moves again, its own lateness, and at most PER_HOUR stacks
an hour. The real-loop tests use a short threshold; the 2-s default runs on a fake clock."""

import asyncio
import logging
import re
import threading
import time

import pytest

from atlas.orchestrator import loopwatch
from atlas.orchestrator.loopwatch import LoopWatch

NAME = "atlas.orchestrator.loopwatch"


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.INFO, logger=NAME)

    def records(level):
        return [r.getMessage() for r in caplog.records if r.name == NAME and r.levelno == level]

    return records


async def blocks_the_loop_here(seconds):
    time.sleep(seconds)  # noqa: ASYNC251 - a synchronous call in a coroutine: the loop stalls


async def test_a_blocking_call_in_a_coroutine_logs_its_frame_then_the_duration(logs):
    watch = LoopWatch({"pulse_evaluate"}, lambda: 3, stall_s=0.5)
    watch.start()
    try:
        await asyncio.sleep(0.3)
        await blocks_the_loop_here(1.5)
        await asyncio.sleep(0.3)
    finally:
        watch.stop()
    # Only this stall's WARNING counts: a loaded runner may add a short stall of its own.
    [warning] = [w for w in logs(logging.WARNING) if "blocks_the_loop_here" in w]
    assert "time.sleep(seconds)" in warning and "watchdog woke" in warning
    assert "jobs running: pulse_evaluate; uploads in flight: 3" in warning
    assert re.match(r"loop stall from \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC: stalled", warning)
    ends = "\n".join(logs(logging.INFO))
    durations = [float(m) for m in re.findall(r"over after ([\d.]+) s$", ends, re.M)]
    assert max(durations) >= 1.5


async def test_normal_running_logs_no_stall_and_stop_leaves_no_thread(logs):
    watch = LoopWatch()
    watch.start()
    thread = watch._thread
    for _ in range(20):
        await asyncio.sleep(0.05)
    watch.stop()
    assert logs(logging.WARNING) == []
    assert thread is not None and not thread.is_alive()
    beat = watch.beat
    await asyncio.sleep(0.25)
    assert watch.beat == beat  # the heartbeat chain stopped too


async def test_a_failing_check_is_logged_once_and_the_watch_goes_on(logs, monkeypatch):
    watch, calls = LoopWatch(tick_s=0.02), []

    def broken(now, late):
        calls.append(now)
        raise RuntimeError("broken check")

    monkeypatch.setattr(watch, "check", broken)
    watch.start()
    await asyncio.sleep(0.3)
    watch.stop()
    assert len(calls) > 2
    assert logs(logging.ERROR) == ["loop watch check failed (logged once)"]


def stalled(watch, start, seconds, late=0.0):
    """A stall on the fake clock: the beat stays at `start`, a check sees it, then it moves."""
    watch.beat = start
    watch.check(start + seconds, late)
    watch.beat = start + seconds + 0.05
    watch.check(start + seconds + 0.1, 0.0)


def test_the_2_s_default_one_warning_per_stall_then_one_info(logs):
    watch = LoopWatch({"calculate", "coverage"})
    watch.loop_thread = threading.get_ident()
    watch.beat = 100.0
    watch.check(101.9, 0.0)  # under STALL_S: nothing
    assert logs(logging.WARNING) == []
    watch.check(102.5, 0.0)
    watch.check(103.5, 0.0)  # the same stall: no second stack
    watch.beat = 104.0
    watch.check(104.05, 0.0)
    [warning] = logs(logging.WARNING)
    assert "stalled 2.5 s so far" in warning and "jobs running: calculate, coverage" in warning
    assert "watchdog woke 0.0 s late: the loop thread was busy or blocked where" in warning
    assert "test_the_2_s_default_one_warning_per_stall_then_one_info" in warning
    assert "stack 1 of 20 this hour" in warning and "other threads:" in warning
    assert logs(logging.INFO)[-1].endswith("over after 4.0 s")


def test_a_late_watchdog_names_the_gil(logs):
    watch = LoopWatch()
    watch.beat = 100.0
    watch.check(103.0, late=2.9)  # the watchdog could not run either: a C call held the GIL
    assert "watchdog woke 2.9 s late: a C call held the GIL" in logs(logging.WARNING)[0]
    watch.beat = 103.05
    watch.check(103.1, late=0.0)  # that stall's end
    watch.beat = 110.0  # the loop already beat again when the watchdog woke 3 s late
    watch.check(110.0 + loopwatch.TICK_S, late=3.0)
    second = logs(logging.WARNING)[1]
    assert "loop running again" in second and "a C call held the GIL" in second
    assert len(logs(logging.INFO)) == 1  # only the first stall's end
    watch.check(110.2, late=0.0)
    assert len(logs(logging.WARNING)) == 2 and len(logs(logging.INFO)) == 1


def test_at_most_20_stacks_an_hour_then_a_count_only(logs):
    watch = LoopWatch()
    for n in range(25):
        stalled(watch, 1000.0 + n * 60, 3.0)
    assert len(logs(logging.WARNING)) == 20
    over = [m for m in logs(logging.INFO) if "stack not logged" in m]
    assert len(over) == 5
    assert over[0].endswith("stack not logged (21 stalls this hour, limit 20 stacks)")
    watch.beat = 2603.95
    infos = len(logs(logging.INFO))
    watch.check(2604.0, late=3.0)  # a late wake past the limit: only counted
    assert len(logs(logging.WARNING)) == 20 and len(logs(logging.INFO)) == infos
    stalled(watch, 2700.0, 3.0)
    assert logs(logging.INFO)[-1].endswith("(27 stalls this hour, limit 20 stacks)")
    stalled(watch, 1000.0 + 3600, 3.0)  # a new hour window: stacks again
    assert len(logs(logging.WARNING)) == 21
    assert "stack 1 of 20 this hour" in logs(logging.WARNING)[-1]
