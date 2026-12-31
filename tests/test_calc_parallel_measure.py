"""CALC-SCALE-1 (#1125): an incremental build's product groups measured in worker processes
(calculate.workers; calculated/parallel_measure.py) give the build one process gives: the
incremental build with workers equals the full calculation, as the one-process build does
(test_calculated_incremental), read back. Workers only read, each over its own connection in the
build's snapshot; the calculation writes their lists in one process's order.
"""

import asyncio
import contextlib
import gc
import json
import os
import pickle
import re
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from calculated_cases import lenient_policy
from test_calculated_hourly_reads import HOUR, floor_hour
from test_calculated_incremental import first_difference, history, without

from atlas.calculated import calculator, network, parallel_measure, store
from atlas.calculated.calculator import calculate
from atlas.orchestrator.control import write_settings
from atlas.storage import connect

pytest_plugins = ["test_storage"]
PRODUCT = r"timing: calculate product [\d.]+ s product=(\S+) private_mb=(\d+)\n"
PARTS = "SELECT kind,part FROM calculated_snapshot_parts WHERE build_id=%s ORDER BY kind,position"


def equal_to_full(database, policy, as_of):
    """The incremental build (with the database's calculate.workers), then the full one: equal
    as read back."""
    new = calculate(database, policy, as_of=as_of, mode="incremental")
    full = calculate(database, policy, as_of=as_of, mode="full")
    a, b = (without(store.read(database, p["snapshot_id"])) for p in (new, full))
    assert json.dumps(a) == json.dumps(b), first_difference(a, b)
    return new


@pytest.mark.asyncio
@pytest.mark.parametrize("fork", [False, True])
async def test_workers_build_what_one_process_builds(fork, database, tmp_path, monkeypatch, capsys):
    end = floor_hour(datetime.now(UTC)) + HOUR
    await history(database, tmp_path, end)
    policy = lenient_policy(tmp_path)
    monkeypatch.setattr(parallel_measure.Measure, "FORK", fork)
    with connect(database) as conn:
        write_settings(conn, {"calculate.workers": 3})
    for hours in (30, 0):  # the second build reuses some lists and counts the others
        payload = equal_to_full(database, policy, end - hours * HOUR)
    err = capsys.readouterr().err
    assert "measure_fallback" not in err and "raw_hours" not in err  # no hour recounted
    assert "calculate: 3 workers for 4 products" in err
    assert "calculate: 3 workers for 4 networks" in err  # the summaries too, equal as well
    for step in ("measured", "summarized"):  # each pool's private memory, a timing line
        assert f"s step={step} workers=3 private_mb=" in err
    assert len(re.findall(PRODUCT, err)) == 2 * 4  # each product's own, in both builds
    with connect(database) as conn:  # every window names a list the build has
        found = conn.execute(
            "SELECT count(*) FILTER (WHERE l.list_id IS NULL) FROM calculated_windows w "
            "LEFT JOIN calculated_lists l USING(list_id) WHERE w.build_id=%s AND w.target=''",
            (int(payload["snapshot_id"]),),
        ).fetchone()
    assert found == (0,)


@pytest.mark.asyncio
async def test_time_slots_counted_once_change_no_answer(database, tmp_path, monkeypatch):
    """CALC-PERF-2: every network summary, here in the workers, counts each time slot once
    (underload.slot_memo()). The same build with every slot counted again at each use (a new
    implementation id, so another build of the same inputs) publishes the same payload, byte
    for byte."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    await history(database, tmp_path, end)
    policy = lenient_policy(tmp_path)
    monkeypatch.setattr(parallel_measure.Measure, "FORK", True)
    with connect(database) as conn:
        write_settings(conn, {"calculate.workers": 3})
    memo = calculate(database, policy, as_of=end, mode="incremental")
    monkeypatch.setattr(calculator, "IMPLEMENTATION_ID", "every slot counted at each use")
    monkeypatch.setattr(network, "slot_memo", contextlib.nullcontext)
    again = calculate(database, policy, as_of=end, mode="incremental")
    assert again["snapshot_id"] != memo["snapshot_id"]
    a, b = (without(store.read(database, p["snapshot_id"])) for p in (memo, again))
    a.pop("implementation_id"), b.pop("implementation_id")
    assert json.dumps(a) == json.dumps(b), first_difference(a, b)
    # The parts too, each list named by its content (the census-pulse lists, kept only under one
    # implementation, are counted again under the new one: new ids, the same rows).
    with connect(database) as conn:
        parts = [named(conn, int(b["snapshot_id"])) for b in (memo, again)]
    assert parts[0] == parts[1] and len(parts[0]) > 1


def named(conn, build_id):
    """A build's parts, in order, each window's list id replaced by the list's content_hash."""
    hashes = dict(conn.execute("SELECT list_id,content_hash FROM calculated_lists"))
    found = []
    for kind, part in conn.execute(PARTS, (build_id,)):
        for window in (part.get("windows") or {}).values() if kind == "product" else ():
            if window.get("lists"):
                window["lists"]["id"] = hashes[window["lists"]["id"]]
        found.append((kind, json.dumps(part, sort_keys=True)))
    return found


@pytest.mark.asyncio
async def test_rollups_recounted_in_the_build_are_measured_in_its_process(
    database, tmp_path, monkeypatch, capsys
):
    """A worker's snapshot lacks the geo rollup hours the build recounts itself; with more of them
    than the workers read raw (all 720 here, with nothing filled before the build) the build
    measures in its own process and says why (fewer: test_calc_parallel_recount.py)."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    await history(database, tmp_path, end)
    policy = lenient_policy(tmp_path)
    monkeypatch.setattr(calculator.rollups, "fill", lambda database, as_of, rule=False: None)
    monkeypatch.setattr(parallel_measure.Measure, "FORK", False)
    with connect(database) as conn:
        write_settings(conn, {"calculate.workers": 3})
    equal_to_full(database, policy, end)
    err = capsys.readouterr().err
    assert "calculate: 1 process (720 geo hours recounted: over_48_hours)" in err
    line = r"timing: calculate measure_fallback [\d.]+ s hours=720 reason=over_48_hours\n"
    assert len(re.findall(line, err)) == 1 and "step=measured" not in err


def test_the_workers_setting_is_a_whole_number_from_1_to_32():
    assert parallel_measure.workers(1) == 1 and parallel_measure.workers(32) == 32
    for wrong in (0, 33, "4", 2.0, None):
        with pytest.raises(ValueError, match="calculate.workers"):
            parallel_measure.workers(wrong)
    assert parallel_measure.measure(None, "full", 4) is None  # the oracle measures here
    assert parallel_measure.measure(None, "incremental", 1) is None


def test_a_product_is_a_task_and_its_lists_are_written_in_the_builds_order(monkeypatch, capsys):
    """_run() yields each task's result in the tasks' order (as the build writes their lists) and
    prints its phase's timing line, and each product's when given their rows; here in this process
    (FORK False)."""
    monkeypatch.setattr(parallel_measure.Measure, "FORK", False)
    measure = parallel_measure.Measure(None, 3)
    found = list(measure._run(lambda task: [k * 10 for k in task], [[1], [2, 3], [4]], 3))
    assert found == [[10], [20, 30], [40]]
    assert not re.findall(PRODUCT, capsys.readouterr().err)
    products = [[("a", "x"), ("a", "y")], [("b", "x")]]
    assert list(measure._run(len, products, 3, [1, 2])) == [2, 1]
    err = capsys.readouterr().err
    assert [product for product, _ in re.findall(PRODUCT, err)] == ["a", "b"]
    assert "s step=len workers=3 private_mb=" in err


def test_the_largest_products_start_first_the_others_in_the_builds_order():
    assert parallel_measure._order([1, 5, 2, 9, 5], 2) == [3, 1, 0, 2, 4]
    assert parallel_measure._order([1, 2], 5) == [1, 0]
    assert parallel_measure._order([0, 0, 0], 2) == [0, 1, 2]


HELD = {}  # the pipe the first task waits on, made before the fork


def held_back(task):
    """Task 0 ends only once task 1, the last one that may start beside it, has run."""
    if task == 0:
        os.read(HELD["read"], 1)
    if task == 1:
        os.write(HELD["write"], b"x")
    return task, os.getpid()


@pytest.mark.timeout(60)
def test_at_most_twice_the_workers_tasks_are_out_at_once(monkeypatch):
    """_Forks: the results in the tasks' order, each from a process of its own, never more than n
    workers at once nor 2 x n tasks started and not yet taken back, also while the first task, not
    one of the largest, holds the others' results back; and no task, no worker."""
    started, found, most, fork = [], [], [0, 0], parallel_measure._fork

    def counted(work, task):
        started.append(task)
        most[0] = max(most[0], len(forks.running) + 1)
        most[1] = max(most[1], len(started) - len(found))
        return fork(work, task)

    monkeypatch.setattr(parallel_measure, "_fork", counted)
    HELD["read"], HELD["write"] = os.pipe()
    order = parallel_measure._order([0, 0, 0, 0, 0, 0, 8, 9], 2)
    forks = parallel_measure._Forks(held_back, range(8), order, 2)
    try:
        for result in forks.results():  # found: those written
            found.append(result)
    finally:
        forks.end()
        os.close(HELD.pop("read")), os.close(HELD.pop("write"))
    assert [task for task, _ in found] == list(range(8))
    assert len({pid for _, pid in found} | {os.getpid()}) == 9
    assert started == [7, 6, 0, 1, 2, 3, 4, 5] and most == [2, 4]
    assert not forks.running and not forks.done
    assert list(parallel_measure._Forks(held_back, [], [], 2).results()) == []
    measure = parallel_measure.Measure(None, 3)
    step = SimpleNamespace(geo_groups=SimpleNamespace(geo=SimpleNamespace(recounted=[])))
    assert measure(step, {}, []) is None and measure.networks([], None) == []


LARGE = 8 << 20  # more than a pipe holds (64 KB): its worker ends only once it is read


def large_later(task):
    """Task 0 ends only once task 2 runs, which starts only once task 1's large result is read."""
    if task == 0:
        os.read(HELD["read"], 1)
    if task == 2:
        os.write(HELD["write"], b"x")
    return b"r" * LARGE if task == 1 else task


@pytest.mark.timeout(60)
def test_a_later_products_large_result_is_read_while_an_earlier_one_runs():
    """Every running worker's pipe is read while the build waits for the first product: a worker
    with a large result ends and frees its place, no hang."""
    HELD["read"], HELD["write"] = os.pipe()
    forks = parallel_measure._Forks(large_later, range(3), range(3), 2)
    try:
        first, large, last = forks.results()
    finally:
        forks.end()
        os.close(HELD.pop("read")), os.close(HELD.pop("write"))
    assert (first, len(large), last) == (0, LARGE, 2)


def doubled(task):
    return [k * 2 for k in task]


def failed(task):
    raise ValueError(f"task {task}")


BUSY = {}  # the pipe a busy worker writes its process id to, made before the fork


def busy(_):
    os.write(BUSY["write"], f"{os.getpid()}\n".encode())
    time.sleep(60)


@pytest.mark.timeout(60)
@pytest.mark.parametrize("handler", ["asyncio", "ctrl-c", "blocked"])
async def test_a_forked_worker_ends_on_a_sigterm_whatever_this_process_does_on_one(handler):
    """PUBLIC-CI-FORK-HANG-1: after an error end() sends each worker left a SIGTERM and waits for
    it to end; a worker outlived the SIGTERM with this process's handler,
    asyncio's (which returns) or a script's Ctrl-C one (scripts/scale/simulate.py, run in a
    test's process before), and the build waited forever (pytest-timeout's 300 s on GitHub's
    runners). Now each worker ends on it, and no worker's signal reaches this process's loop (the
    wakeup fd it inherited)."""
    loop, seen = asyncio.get_running_loop(), []
    loop.add_signal_handler(signal.SIGTERM, seen.append, "SIGTERM")
    if handler == "ctrl-c":  # conftest.sigterm_restored() puts back the default
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    if handler == "blocked":  # the build's own SIGTERM blocked: its workers' is not
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        BUSY["read"], BUSY["write"] = os.pipe()
        forks = parallel_measure._Forks(busy, [0, 1], [0, 1], 2)
        try:  # both workers in a task, so end() can end them only by a SIGTERM
            forks._start()
            workers = [process for _, process in forks.running.values()]
            with os.fdopen(BUSY["read"]) as read:
                pids = {int(read.readline()) for _ in range(2)}
            assert pids == {w.pid for w in workers}
        finally:
            forks.end()
            os.close(BUSY.pop("write"))
        assert [w.exitcode for w in workers] == [-signal.SIGTERM] * 2
        await asyncio.sleep(0.2)  # a worker's SIGTERM written to the loop's wakeup fd: seen
    finally:
        mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
        loop.remove_signal_handler(signal.SIGTERM)
    assert seen == []
    assert (signal.SIGTERM in mask) == (handler == "blocked")  # _fork() put back the mask


def test_a_workers_start_makes_sigterm_fatal_and_unblocked():
    """_started(), which a forked worker runs first (here in this process, which the coverage
    sees): the default SIGTERM, unblocked also in a mask that had it, and no wakeup fd."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # conftest puts it back
    read, write = os.pipe()
    os.set_blocking(write, False)
    wakeup = signal.set_wakeup_fd(write)
    try:
        parallel_measure._started(before | {signal.SIGTERM})
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert signal.SIGTERM not in signal.pthread_sigmask(signal.SIG_BLOCK, [])
        assert signal.set_wakeup_fd(-1) == -1
    finally:
        signal.set_wakeup_fd(wakeup)
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        os.close(read)
        os.close(write)


@pytest.mark.timeout(60)
async def test_the_workers_end_after_the_tasks_and_after_a_failed_one():
    """The tasks' results in order; a failed task's error raised with the worker's traceback, the
    workers left killed; with this process's SIGTERM handler one that returns, as above."""
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, lambda: None)
    try:
        measure = parallel_measure.Measure(None, 3)
        assert list(measure._run(doubled, [[1], [2, 3], [4]], 3)) == [[2], [4, 6], [8]]
        with pytest.raises(ValueError, match="task") as error:
            list(measure._run(failed, [[1], [2]], 2))
        assert "in failed" in error.value.__notes__[0]
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def failed_beside_a_busy_one(task):
    if task == 0:
        busy(task)
    os.read(HELD["read"], 1)  # once the other works
    raise ValueError("failed beside")


@pytest.mark.timeout(60)
def test_a_failed_task_kills_the_workers_left(monkeypatch):
    workers, fork = [], parallel_measure._fork

    def kept(work, task):
        workers.append(fork(work, task))
        return workers[-1]

    monkeypatch.setattr(parallel_measure, "_fork", kept)
    HELD["read"], HELD["write"] = BUSY["read"], BUSY["write"] = os.pipe()
    try:
        with pytest.raises(ValueError, match="failed beside"):
            list(parallel_measure.Measure(None, 2)._run(failed_beside_a_busy_one, [0, 1], 2))
    finally:
        os.close(HELD.pop("read")), os.close(HELD.pop("write"))
        BUSY.clear()
    assert [process.exitcode for _, process in workers] == [-signal.SIGTERM, 0]


def killed(task):
    os.kill(os.getpid(), signal.SIGKILL)


@pytest.mark.timeout(60)
def test_a_killed_worker_fails_the_build():
    """A worker the kernel kills (out of memory) gives no result: the build fails at once, naming
    its task, and does not wait for it."""
    measure = parallel_measure.Measure(None, 2)
    with pytest.raises(RuntimeError, match=r"exit code -9, no result: task \['a'\]"):
        list(measure._run(killed, [["a"]], 2))


class Unpicklable(Exception):
    def __init__(self, a, b):
        super().__init__(f"{a} {b}")


def test_a_workers_result_or_error_goes_into_its_pipe(monkeypatch):
    """_worker() (here in this process, which the coverage sees): the pickled result, or the error,
    as its text when it cannot be pickled and read back."""

    def refused(task):
        raise Unpicklable(task, "refused")

    monkeypatch.setattr(parallel_measure, "_started", lambda mask: None)
    sent, closed = [], []
    reader = SimpleNamespace(close=lambda: closed.append(True))
    writer = SimpleNamespace(send_bytes=sent.append)
    try:
        for work in (doubled, failed, refused):
            parallel_measure._worker(work, [1], (reader, writer), set())
    finally:
        gc.unfreeze()
    assert sent[::2] == [b"ok", b"error", b"error"] and len(closed) == 3
    result, error, text = map(pickle.loads, sent[1::2])
    assert result == [2] and type(error) is ValueError and type(text) is RuntimeError
    assert "Unpicklable: [1] refused" in str(text)


ROWS = {}  # each product's rows, made before the fork


def read_rows(task):
    return sum(row["counters"]["completed"] for key in task for row in ROWS[key])


@pytest.mark.skipif(not Path("/proc/self/smaps_rollup").exists(), reason="Linux /proc only")
def test_a_worker_holds_the_copies_of_one_product_only(capsys):
    """CALC-MEM-3: with one worker at a time, the small product measured after the large one does
    not hold the large one's copied pages (a worker kept for the whole phase did)."""
    sizes = {("large", "x"): 200_000, ("small", "x"): 100}
    ROWS.update({k: [{"counters": {"completed": n}} for n in range(m)] for k, m in sizes.items()})
    try:
        measure = parallel_measure.Measure(None, 2)
        found = list(measure._run(read_rows, [[k] for k in sizes], 1, list(sizes.values())))
    finally:
        ROWS.clear()
    assert found == [sum(range(m)) for m in sizes.values()]
    private = {product: int(mb) for product, mb in re.findall(PRODUCT, capsys.readouterr().err)}
    assert private["large"] - private["small"] > 20, private


def copied(groups):
    """The private memory (MB) a forked worker gains reading every row of groups[0]."""
    gc.freeze()
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # the worker
        before = parallel_measure.private_mb()
        touched = sum(row["counters"]["completed"] for row in groups[0])
        os.write(write, f"{parallel_measure.private_mb() - before} {touched}".encode())
        os._exit(0)
    os.close(write)
    found = int(os.read(read, 100).split()[0])
    os.waitpid(pid, 0)
    gc.unfreeze()
    return found


@pytest.mark.skipif(not Path("/proc/self/smaps_rollup").exists(), reason="Linux /proc only")
def test_a_worker_copies_the_pages_of_its_groups_only():
    """Objects made group by group (calculator._group_inputs(); the runs and the pulse buckets
    read network by network): a forked worker reading one group of four copies the pages of that
    group; made interleaved (in time order, as before), the pages of all four."""

    def made(order):
        groups = [[] for _ in range(4)]
        for g, n in order:
            groups[g].append({"bucket_start": n, "counters": {"completed": n, "successes": n}})
        return groups

    rows = range(200_000)
    together = copied(made([(n // 50_000, n) for n in rows]))
    interleaved = copied(made([(n % 4, n) for n in rows]))
    assert interleaved > 10 and together < interleaved / 2, (together, interleaved)
