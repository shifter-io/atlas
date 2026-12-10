"""Where an import's time goes and which lock stage a lock timeout hit (INGEST-LOCK-LOG-1).

The import sends its statements in a pipeline: its lock statements go out together and an error
shows at a later statement or sync, so a stage set in Python before each statement would always
name the last one queued. Instead, after each lock statement the import queues
`SELECT clock_timestamp()` (a mark) in the same pipeline, with no round trip or sync of its own:
a failed statement leaves every later mark without a result, so the first mark with none names
the stage, and the answered marks' server times give the waits. Locks, their order and the lock
timeout stay as they were. Inside a step the same marks time its statements (INGEST-LOCK-LOG-3):
a mark of the step before each of STATEMENTS, and one of its name after it.

IMPORT-LOCK-SCOPE-1 and -2: the shared step, before the network's lock, stages the batch and adds
its shared rows (SHARED) in transactions of their own; the marks read start, ingest_shared, shared
(and SHARED), network, run, write (and WRITES), counters, commit; a new day's partitions add
partition and a second start and ingest_shared after the first.
"""

from __future__ import annotations

import logging
import time
import uuid

from psycopg.rows import tuple_row

log = logging.getLogger("atlas.storage")

SLOW_SECONDS = 5.0  # an import taking longer logs its timing line
# The stages whose time the timing line names: each mark closes the stage of the same name.
WAITS = ("ingest_shared", "shared", "network", "run", "partition", "write")
# The steps' statements timed apart (their marks), in the order an import sends them: the shared
# step's, then the write step's. The timing line's "other" is the rest of the write step, and
# "shared" and "write" in WAITS each whole step (shared from the first round trip's reads on). A
# statement over STATEMENT_SLOW is named. The shared step stages the batch, then adds its
# addresses, releases and names in one transaction, its check and per-IP enrichment in a second.
SHARED = ("staging", "ip_addresses", "releases", "names", "enrichment_check", "ip_enrichment")
# The pool and scope memberships went with schema v25 (IP-RETENTION-2), and with them their mark.
WRITES = ("observations", "product_ips", "counters")
STATEMENTS = SHARED + WRITES
STEPS = ("shared", "write")
STATEMENT_SLOW = 2.0
INGEST_LOCK, RUN_LOCK, NETWORK_LOCK = 817452901, 817452904, 817452906
# Retired, never reused: the global overlap lock that imports took until INGEST-OVERLAP-OFF-1.
OVERLAP_LOCK = 817452905


class Marks:
    """The marks of one import, (stage, cursor) in the order the import queued them."""

    def __init__(self) -> None:
        self.marks: list[tuple[str, object]] = []
        self.began = time.monotonic()

    def mark(self, conn, stage: str) -> None:
        """Queue the server's clock once the statements before it have run: it closes stage.
        Listed before it is sent: the send may raise an earlier statement's error."""
        cursor = conn.cursor(row_factory=tuple_row)
        self.marks.append((stage, cursor))
        cursor.execute("SELECT clock_timestamp()")

    def failed(self) -> str:
        """The stage of the statement that failed: the first mark with no result."""
        stages = (stage for stage, cursor in self.marks if cursor.pgresult is None)
        return next(stages, "other")  # after every mark, or on another connection

    def step(self) -> str:
        """The step of the statement that failed: the last step's mark before failed()'s."""
        step = "write"
        for stage, cursor in self.marks:
            if cursor.pgresult is None:
                break
            step = stage if stage in STEPS else step
        return step

    def seconds(self) -> dict[str, float]:
        """Per stage, the seconds its statements took (summed over a begin's retry), from the
        answered marks; per step, its marks' and its statements'; "held" from the network lock
        taken to the last answered mark."""
        times = [(s, c.fetchone()[0]) for s, c in self.marks if c.pgresult is not None]
        took: dict[str, float] = {}
        steps, step = dict.fromkeys(STEPS, 0.0), None
        for (_, before), (stage, at) in zip(times, times[1:], strict=False):
            seconds = (at - before).total_seconds()
            took[stage] = took.get(stage, 0.0) + seconds
            step = stage if stage in STEPS else step if stage in STATEMENTS else None
            if step:
                steps[step] += seconds
        networks = [at for stage, at in times if stage == "network"]
        if networks:
            took["held"] = (times[-1][1] - networks[-1]).total_seconds()
        took["other"] = took.get("write", 0.0)
        return took | steps

    def log_slow(self, runs) -> None:
        """One INFO line when the import took more than SLOW_SECONDS, failed or not."""
        total = time.monotonic() - self.began
        if total <= SLOW_SECONDS:
            return
        took = self.seconds()
        parts = (*WRITES, "other")
        log.info(
            "slow import of batch %s (%s): %.1fs; waits %s; network lock held %.1fs; "
            "commit %.1fs; %d IP rows; shared step %s; write step %s; over %.0fs: %s",
            ",".join(str(run.batch_id) for run in runs),
            ",".join(sorted({run.provider for run in runs})),
            total,
            " ".join(f"{stage}={took.get(stage, 0.0):.1f}s" for stage in WAITS),
            took.get("held", 0.0),
            took.get("commit", 0.0),
            sum(len(run.ips) for run in runs),
            " ".join(f"{stage}={took.get(stage, 0.0):.1f}s" for stage in SHARED),
            " ".join(f"{stage}={took.get(stage, 0.0):.1f}s" for stage in parts),
            STATEMENT_SLOW,
            ",".join(s for s in (*SHARED, *parts) if took.get(s, 0.0) > STATEMENT_SLOW) or "none",
        )


def quietly(call, *args) -> None:
    """call(*args), a lock logging step: its failure logs one DEBUG line and never replaces the
    import's own error or result, so a 503 "busy; retry" stays a 503 (INGEST-LOCK-LOG-2)."""
    try:
        call(*args)
    except Exception as exc:  # boundary: logging only, whatever it raised
        log.debug("lock logging %s failed: %r", getattr(call, "__name__", call), exc)


def attach(error, marks: Marks, runs) -> None:
    """Name the failed stage on error (ingest_stage) and the advisory lock it waited for
    (ingest_lock: pg_locks' classid, objsubid, its keys and whether they are hashtext()'s
    arguments); None for a stage that takes no advisory lock (shared, write, commit). A failure in
    one of a step's STATEMENTS is stage shared or write with that statement (ingest_statement)."""
    stage = marks.failed()
    error.ingest_statement = stage if stage in STATEMENTS else None
    stage = marks.step() if stage in STATEMENTS else stage
    providers = sorted({run.provider for run in runs})
    locks = {
        "ingest_shared": (0, 1, [str(INGEST_LOCK)], False),
        "partition": (0, 1, [str(INGEST_LOCK)], False),  # the ingest lock, exclusively
        "network": (NETWORK_LOCK, 2, providers, True),
        "run": (RUN_LOCK, 2, [str(uuid.UUID(str(run.run_id))) for run in runs], True),
    }
    error.ingest_lock = locks.get(stage)
    error.ingest_stage = f"network:{','.join(providers)}" if stage == "network" else stage
