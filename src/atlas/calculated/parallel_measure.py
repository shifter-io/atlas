"""build()'s product groups measured in worker processes (CALC-SCALE-1, calculate.workers).

The hourly build measured every product group (product_windows.measure()) one after another
on the calculation's one connection: ~290 s of Python in production while the database ran
about one of the build's queries at a time. With calculate.workers N > 1 an incremental build
measures in forked workers, at most N at once, once its inputs are read (no helper thread runs
then: the prefetcher is not started). A product is a task and has a worker of its own, which ends
with it. The N products with the most bucket rows start first, the others in the build's order,
at most 2 x N products started and not yet written (_Forks): a finished result waits, pickled, for
the products before it. A worker opens its own connection importing the build's snapshot
(parallel_reads.snapshot_connection()) for the product's geo rows and missed windows' inputs,
measures its groups and writes nothing: it returns each group with its windows, its fleet members
and its lists to write (Incremental.deferred), in one pickle, so a window's list reference is
still the one its group holds. The calculation writes each product's lists as its result comes
back, in the products' order, as one process would (the same list ids); once the workers are gone
it puts back each group's windows and fleet members (their rows are its own bucket rows of the
window) and goes on as before.

A forked worker shares the build's memory until it writes a page, and reading an object writes its
reference count: so the build makes each network's objects together (the runs and the pulse
buckets are read network by network, each group's bucket rows made group by group), and a worker
copies the pages of its own networks rather than of every one (CALC-SCALE-1: 2 GB a worker at 19 h
of data, when they were made in time order). The copies are given back only when the worker ends,
so a worker measures one product (CALC-MEM-3: kept for the whole phase, each held the copies of
every product it had measured, 6 GiB after 37 min and rising): the workers together hold at most
N times the largest product's copies. Each product prints a timing line "calculate product" with
its worker's seconds and private memory at its end, and each phase one, "calculate workers", with
its workers' largest private memory and the sum of them all (one after another, not held at once).

A worker's snapshot holds what was committed when the build began, not the build's own writes.
Its reads (geo rollups, observations, enrichment, product IPs, runs) are all committed before the
build, except the geo rollup hours the build recounts in its own transaction (rollups.refresh():
what went stale since rollups.fill(), when an import committed in between). The workers read
those hours from run_geo_buckets instead (ProductGeo.committed(), CALC-PAR-2), with the same rows.
Each raw hour adds to every product's read (48 hours about 3 s to its 12 s on the generator's
data), so with more than RAW_HOURS of them (runs replaced over a longer span, or a late verdict
on one) the build measures in its own process, where the rollups are seen, and says so (_alone()).

The network summaries (network.summaries(): Python over every bucket row of each network) are
made the same way, a network a task and a worker; they read nothing from the database. Each
window's "_lead" (its headline group's window) is put back here, to the build's own group.
"""

from __future__ import annotations

import gc
import multiprocessing
import pickle
import signal
import sys
import time
import traceback
from collections import deque
from contextlib import closing
from datetime import timedelta
from functools import partial
from multiprocessing.connection import wait
from pathlib import Path
from types import SimpleNamespace

from psycopg.rows import dict_row

from .. import sizing, timing
from . import browser, network, parallel_reads, product_windows
from .aggregate import in_window

MOST = 32  # calculate.workers at most
RAW_HOURS = 48  # recounted geo hours the workers read raw at most
_STATE = {}  # what the forked workers inherit: the build's step, groups and snapshot


def measure(conn, mode, n=None):
    """An incremental build's (or a recount's) Measure in calculate.workers (or n) workers; None
    measures in this process: one worker, or the full calculation (the oracle)."""
    if mode == "full":
        return None
    n = workers(sizing.limit(conn, "calculate.workers") if n is None else n)
    return Measure(conn, n) if n > 1 else None


def workers(value):
    """calculate.workers, checked: 1 measures in the calculation's own process."""
    if type(value) is not int or not 1 <= value <= MOST:
        raise ValueError(f"calculate.workers must be a whole number from 1 to {MOST}")
    return value


class Measure:
    """calculator._measure()'s measuring of every product's groups, in `n` forked workers (FORK
    False: the same shares one after another in this process, which the tests use)."""

    FORK = True

    def __init__(self, conn, n):
        self.conn, self.n = conn, workers(n)

    def __call__(self, step, groups, products):
        if not products:
            return
        geo = step.geo_groups.geo
        recounted = len(geo.recounted)
        if recounted > RAW_HOURS:
            _alone(step, groups, products, recounted)
            return
        exported = parallel_reads.export(self.conn)
        info = SimpleNamespace(dsn=self.conn.info.dsn, password=self.conn.info.password)
        _STATE.update(step=step, groups=groups, snapshot=(SimpleNamespace(info=info), exported))
        n = min(self.n, len(products))
        print(f"calculate: {n} workers for {len(products)} products", file=sys.stderr)
        measured = {}
        raw = {"raw_hours": recounted, "raw_days": geo.raw_days()} if recounted else {}
        rows = [sum(len(step.bucket_groups.get(key, ())) for key in keys) for keys in products]
        try:  # a product a task, its lists written as it comes back, in the build's order
            with closing(self._run(_measured, products, n, rows, **raw)) as parts:
                for keys, part in zip(products, parts, strict=True):
                    measured |= _written(step, keys, part)
        finally:
            _STATE.clear()
        for keys in products:  # the workers are gone: no page of theirs is copied
            for key in keys:
                _apply(step, key, groups[key], measured[key])

    def networks(self, found, context):
        """network.summaries()'s entries of found ([(network key, its groups by window label)])
        in workers (network.summary()), with each window's "_lead" the build's own group's."""
        if not found:
            return []
        n = min(self.n, len(found))
        print(f"calculate: {n} workers for {len(found)} networks", file=sys.stderr)
        _STATE.update(networks=found, context=context)
        try:  # a network a task
            parts = list(self._run(_summarized, [[i] for i in range(len(found))], n))
        finally:
            _STATE.clear()
        summarized = {i: result for part in parts for i, result in part.items()}
        entries = []
        for i, (_, labels) in enumerate(found):
            entry, lead = summarized[i]
            group = next(p for p in _groups(labels) if p["id"] == lead)
            for label, w in entry["windows"].items():
                w["_lead"] = group["windows"].get(label, {})
            entries.append(entry)
        return entries

    def _run(self, work, tasks, n, rows=None, **detail):
        """work(task) of each task, in order, each from a forked worker of its own, at most n at
        once (FORK); then a timing line "calculate workers" with the workers' largest private
        memory (MB) and the sum of them all. rows: the products' bucket rows (each task a
        product's group keys): the largest start first, and each prints its own line. detail: what
        the workers' line says besides."""
        began, private = time.monotonic(), []
        if self.FORK:
            gc.freeze()  # the workers leave the build's objects unscanned: fewer copied pages
            found = _Forks(partial(_private, work), tasks, _order(rows or [0] * len(tasks), n), n)
            results = found.results()
        else:
            results = (_private(work, task) for task in tasks)
        try:
            for task, (part, seconds, mb) in zip(tasks, results, strict=True):
                private.append(mb)
                if rows:
                    product = task[0][0]
                    timing.line("calculate", "product", seconds, product=product, private_mb=mb)
                yield part
        finally:
            if self.FORK:  # after an error: the workers left are killed (SIGTERM)
                found.end()
                gc.unfreeze()
        timing.line(
            "calculate",
            "workers",
            time.monotonic() - began,
            step=work.__name__.strip("_"),
            workers=n,
            private_mb=max(private, default=0),
            private_total_mb=sum(private),
            **detail,
        )


def _alone(step, groups, products, recounted):
    """Measure every product in this process, which sees the recounted geo hours' rollups: more
    than the workers may read raw; its timing line "calculate measure_fallback" says why."""
    reason = f"over_{RAW_HOURS}_hours"
    print(f"calculate: 1 process ({recounted} geo hours recounted: {reason})", file=sys.stderr)
    with timing.stage("calculate", "measure_fallback", hours=recounted, reason=reason):
        for keys in products:
            for key in keys:
                product_windows.measure(step, key, groups[key])


def _order(rows, n):
    """The order the tasks start in: the n with the most rows, largest first, then the others in
    their own order. Largest first throughout would hold every result until a small first task,
    started last, is done."""
    first = sorted(range(len(rows)), key=lambda i: -rows[i])[:n]
    return [*first, *(i for i in range(len(rows)) if i not in first)]


class _Forks:
    """work(task) of each task in a worker of its own, forked from this thread, so with the
    build's pages as they are now, and gone, its copies with it, once its result is read: at most
    n at once, started in `order` (_order()), at most 2 x n started whose result is not yet taken.
    The next result to take is always one of the first n or the next to start, so none waits for
    a worker that cannot start."""

    def __init__(self, work, tasks, order, n):
        self.work, self.tasks, self.n = work, tasks, n
        self.order = deque(order)
        self.running = {}  # a worker's pipe -> (its task's index, its process)
        self.done = {}  # a task's index -> its pickled result, not yet taken

    def results(self):
        """Each task's result, in the tasks' order. While one is waited for, every running
        worker's pipe is read: none waits on a full pipe for an earlier task."""
        for i in range(len(self.tasks)):
            self._start()
            while i not in self.done:
                self._collect(wait(list(self.running)))
                self._start()
            self._collect(wait(list(self.running), 0))
            self._start()  # they work while the caller writes this one, still one of the 2 x n
            yield pickle.loads(self.done.pop(i))

    def _start(self):
        n = self.n
        while self.order and len(self.running) < n and len(self.running) + len(self.done) < 2 * n:
            i = self.order.popleft()
            reader, process = _fork(self.work, self.tasks[i])
            self.running[reader] = (i, process)

    def _collect(self, readers):
        """Read the ready workers' results and wait for each to end; a failed task's error, or a
        worker that ended without a result (killed, out of memory), is raised here."""
        for reader in readers:
            i, process = self.running[reader]
            try:
                ok = reader.recv_bytes() == b"ok"
                found = reader.recv_bytes()
            except (EOFError, OSError) as e:
                process.join()
                text = f"calculate: a worker ended with exit code {process.exitcode}, no result"
                raise RuntimeError(f"{text}: task {self.tasks[i]}") from e
            process.join()
            reader.close()
            del self.running[reader]
            if not ok:
                raise pickle.loads(found)
            self.done[i] = found

    def end(self):
        """Kill the workers left, if any."""
        for _, process in self.running.values():
            process.terminate()
        for reader, (_, process) in self.running.items():
            process.join()
            reader.close()
        self.running.clear()


def _fork(work, task):
    """(the pipe its result comes from, the process) of a forked worker doing work(task), which a
    SIGTERM ends whatever this process does on one (PUBLIC-CI-FORK-HANG-1): a fork copies this
    process's handler, and a worker whose inherited handler returns (asyncio's, which only wakes
    this process's loop) outlived end()'s SIGTERM, which waited forever. SIGTERM is blocked over
    the fork, so a worker is forked with it blocked and takes it only once _started() has made it
    fatal."""
    context = multiprocessing.get_context("fork")
    reader, writer = context.Pipe(duplex=False)
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        args = (work, task, (reader, writer), blocked)
        process = context.Process(target=_worker, args=args, daemon=True)
        process.start()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        writer.close()  # the worker's copy is the only one: its end is this pipe's end
    return reader, process


def _worker(work, task, pipe, mask):
    """A forked worker: work(task)'s result into its pipe, or its error."""
    _started(mask)
    reader, writer = pipe
    reader.close()  # else, the build killed, a worker would wait forever to write to itself
    gc.freeze()  # also the results the build took in since _run() froze its objects
    try:
        ok, found = b"ok", pickle.dumps(work(task))
    except Exception as e:
        ok, found = b"error", _pickled_error(e)
    writer.send_bytes(ok)
    writer.send_bytes(found)


def _pickled_error(e):
    """e with the worker's traceback as a note; its text when it does not come back from pickle."""
    text = traceback.format_exc()
    try:
        e.add_note(text)
        found = pickle.dumps(e)
        pickle.loads(found)
    except Exception:
        return pickle.dumps(RuntimeError(text))
    return found


def _started(mask):
    """A forked worker's start: SIGTERM ends it, no signal wakes the build's loop (the wakeup
    fd it inherited), then this process's own signal mask (`mask`, from before _fork()) without
    SIGTERM, also when the build had it blocked."""
    signal.set_wakeup_fd(-1)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask - {signal.SIGTERM})


def _private(work, task):
    """(work(task), its seconds, this process's private memory in MB once it is done)."""
    began = time.monotonic()
    found = work(task)
    return found, time.monotonic() - began, private_mb()


def private_mb():
    """This process's private memory (MB): its pages no other process shares, as a forked
    worker's copies of the build's pages; from /proc/self/smaps_rollup (Linux), else 0."""
    try:
        text = Path("/proc/self/smaps_rollup").read_text()
    except OSError:
        return 0
    names = ("Private_Clean:", "Private_Dirty:")
    return sum(int(line.split()[1]) for line in text.splitlines() if line.startswith(names)) // 1024


def _groups(labels):
    """A network's groups (each once), from its groups by window label."""
    return list({p["id"]: p for ms in labels.values() for p in ms}.values())


def _measured(share):
    """A worker's task, one product's groups: {key: (group, {window label: fleet member}, its
    lists to write)}."""
    step, groups = _STATE["step"], _STATE["groups"]
    source, geo = step.source, step.geo_groups.geo
    kept = (source.conn, source.deferred)  # the build's: neither used nor closed here
    conn = parallel_reads.snapshot_connection(*_STATE["snapshot"])
    conn.row_factory = dict_row  # as the build's own connection reads
    source.conn, source.deferred, step.geo_groups.geo = conn, {}, geo.committed(conn)
    try:
        found = {}
        for key in share:
            p = groups[key]
            product_windows.measure(step, key, p)
            members = {}  # what measure() added to the build's state, taken back out
            for label in p["windows"]:
                members[label] = step.fleet_groups[p["cohort"], label].pop()[3]
                step.sets.pop((key, label))
            found[key] = (p, members, source.deferred.pop(key, None))
        return found
    finally:
        (source.conn, source.deferred), step.geo_groups.geo = kept, geo
        conn.close()


def _summarized(share):
    """A worker's share of the networks: {index: (entry, its headline group's id)}; "_lead"
    left out (the build's own group's window is put back: Measure.networks())."""
    found, context = _STATE["networks"], _STATE["context"]
    summarized = {}
    for i in share:
        entry, lead = network.summary(found[i][1], context)
        for w in entry["windows"].values():
            w["_lead"] = None
        summarized[i] = (entry, lead)
    return summarized


def _written(step, keys, part):
    """Write the lists of a product's groups (_measured()'s part) in one process's order, so with
    the same list ids: {key: (group, its fleet members)}."""
    found = {}
    for key in keys:
        group, members, unwritten = part[key]
        if unwritten is not None:
            step.source.write_deferred(unwritten, step.build_id)
        found[key] = (group, members)
    return found


def _apply(step, key, p, measured):
    """Put a worker's measured group back in the build, its lists already written: its windows
    (in the group the build holds), its fleet members and IP sets, as product_windows.measure()
    leaves them."""
    found, members = measured
    if found is not p:  # a worker's copy (fork); in this process (fork False) the group itself
        p.clear()
        p.update(found)
    raw, _ = browser.split(step.bucket_groups[key])
    for label, w in p["windows"].items():
        since = step.as_of - timedelta(hours=w["period"]["hours"])
        rows = in_window(raw, since, step.as_of, w["period"]["hours"])
        seen = step.source.seen(key, since, step.as_of)
        step.fleet_groups[(p["cohort"], label)].append((p, rows, seen, members[label]))
        step.sets[(key, label)] = set()
