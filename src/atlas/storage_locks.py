"""Where an import's time goes and which lock stage a lock timeout hit (INGEST-LOCK-LOG-1).

The import sends its statements in a pipeline: its lock statements go out together and an error
shows at a later statement or sync, so a stage set in Python before each statement would always
name the last one queued. Instead, after each lock statement the import queues
`SELECT clock_timestamp()` (a mark) in the same pipeline, with no round trip or sync of its own:
a failed statement leaves every later mark without a result, so the first mark with none names
the stage, and the answered marks' server times give the waits. Locks, their order and the lock
timeout stay as they were.
"""

from __future__ import annotations

import logging
import time
import uuid

from psycopg.rows import tuple_row

log = logging.getLogger("atlas.storage")

SLOW_SECONDS = 5.0  # an import taking longer logs its timing line
# The stages whose time the timing line names: each mark closes the stage of the same name.
WAITS = ("ingest_shared", "network", "run", "partition", "write", "overlap")
INGEST_LOCK, OVERLAP_LOCK, RUN_LOCK, NETWORK_LOCK = 817452901, 817452905, 817452904, 817452906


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

    def seconds(self) -> dict[str, float]:
        """Per stage, the seconds its statements took (summed over a begin's retry), from the
        answered marks; "held" from the network lock taken to the last answered mark."""
        times = [(s, c.fetchone()[0]) for s, c in self.marks if c.pgresult is not None]
        took: dict[str, float] = {}
        for (_, before), (stage, at) in zip(times, times[1:], strict=False):
            took[stage] = took.get(stage, 0.0) + (at - before).total_seconds()
        networks = [at for stage, at in times if stage == "network"]
        if networks:
            took["held"] = (times[-1][1] - networks[-1]).total_seconds()
        return took

    def log_slow(self, runs) -> None:
        """One INFO line when the import took more than SLOW_SECONDS, failed or not."""
        total = time.monotonic() - self.began
        if total <= SLOW_SECONDS:
            return
        took = self.seconds()
        log.info(
            "slow import of batch %s (%s): %.1fs; waits %s; network lock held %.1fs; "
            "in _overlap %.1fs; %d IP rows",
            ",".join(str(run.batch_id) for run in runs),
            ",".join(sorted({run.provider for run in runs})),
            total,
            " ".join(f"{stage}={took.get(stage, 0.0):.1f}s" for stage in WAITS),
            took.get("held", 0.0),
            took.get("overlap", 0.0) + took.get("commit", 0.0),
            sum(len(run.ips) for run in runs),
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
    arguments); None for a stage that takes no advisory lock (write, commit)."""
    stage = marks.failed()
    providers = sorted({run.provider for run in runs})
    locks = {
        "ingest_shared": (0, 1, [str(INGEST_LOCK)], False),
        "partition": (0, 1, [str(INGEST_LOCK)], False),  # the ingest lock, exclusively
        "network": (NETWORK_LOCK, 2, providers, True),
        "run": (RUN_LOCK, 2, [str(uuid.UUID(str(run.run_id))) for run in runs], True),
        "overlap": (0, 1, [str(OVERLAP_LOCK)], False),
    }
    error.ingest_lock = locks.get(stage)
    error.ingest_stage = f"network:{','.join(providers)}" if stage == "network" else stage
