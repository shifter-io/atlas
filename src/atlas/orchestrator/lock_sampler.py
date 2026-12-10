"""The hour-start lock sampler (INGEST-LOCK-LOG-3): while `results.lock_sampler` is on, from HH:00
to HH:10, every EVERY_S seconds, one read of the sessions that hold a network's lock (the advisory
lock 817452906, two-integer form) in a transaction older than HELD_S seconds: what each waits on
(wait_event_type, wait_event), the pids blocking it and its networks; then the blocking pids that
hold no network lock. One INFO line per sample that finds any.

Read-only and bounded: at most ROWS sessions and ROWS blockers a sample, one pooled connection per
sample with lock_holders' 2-s statement timeout, SECONDS a sample in all, so at most 120 lines an
hour. Quiet: a failed sample is counted, and only the window's first failure is logged. The job
(job_table, at minute 0) reads the setting once per window and does nothing outside it.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import psycopg

from .. import storage_locks
from ..storage_locks import NETWORK_LOCK
from . import lock_holders
from .db import Database, setting

log = logging.getLogger(__name__)

SETTING = "results.lock_sampler"
UNTIL_MINUTE, EVERY_S, HELD_S = 10, 5, 5
ROWS, SECONDS = lock_holders.ROWS, lock_holders.SECONDS
# The transaction's start stands for the lock's: an import takes its networks' locks first.
# pg_locks is read once (n); pg_blocking_pids() runs only on the ROWS sessions kept.
SAMPLE = (
    "WITH n AS MATERIALIZED (SELECT pid,objid FROM pg_locks WHERE locktype='advisory' AND granted "
    "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
    f"AND classid={NETWORK_LOCK} AND objsubid=2) "
    "SELECT a.pid,round(extract(epoch FROM now()-a.xact_start)) xact_age,a.state,"
    "a.wait_event_type,a.wait_event,pg_blocking_pids(a.pid) blockers,(SELECT string_agg(p.id,"
    "',' ORDER BY p.id) FROM n JOIN providers p ON n.objid=(hashtext(p.id)::bigint & 4294967295)"
    "::oid WHERE n.pid=a.pid) networks FROM (SELECT * FROM pg_stat_activity WHERE xact_start<"
    "now()-make_interval(secs=>%s) AND pid IN (SELECT pid FROM n) ORDER BY xact_start "
    f"LIMIT {ROWS}) a ORDER BY a.xact_start"
)


def now() -> datetime:
    return datetime.now(UTC)


async def job(db: Database) -> dict[str, Any]:
    """Sample the hour start while the setting is on; at once {"skipped": ...} otherwise."""
    if now().minute >= UNTIL_MINUTE:
        return {"skipped": "outside HH:00-HH:10"}
    try:
        enabled = await asyncio.wait_for(_enabled(db), SECONDS)
    except (psycopg.Error, OSError, TimeoutError) as exc:
        log.info("lock sampler: setting unread: %r", exc)
        return {"skipped": "setting unread"}
    if not enabled:
        return {"skipped": "off"}
    counts = {"samples": 0, "lines": 0, "failed": 0}
    while (moment := now()).minute < UNTIL_MINUTE:
        await sample(db, counts)
        await asyncio.sleep(EVERY_S - (now() - moment).total_seconds() % EVERY_S)
    return counts


async def _enabled(db: Database) -> Any:
    async with db.connection() as conn:
        return await setting(conn, SETTING)


async def sample(db: Database, counts: dict[str, int]) -> None:
    """One sample, its line logged when it found any; a failure counted, the first one logged."""
    counts["samples"] += 1
    try:
        rows, blockers = await asyncio.wait_for(_read(db), SECONDS)
    except (psycopg.Error, OSError, TimeoutError) as exc:
        counts["failed"] += 1
        if counts["failed"] == 1:
            log.info("lock sampler: sample failed (later failures only counted): %r", exc)
        return
    if rows:
        counts["lines"] += 1
        storage_locks.quietly(_logged, rows, blockers)


def _logged(rows: list, blockers: list) -> None:
    log.info(
        "lock sampler: %d sessions held a network lock over %ss: %s%s",
        len(rows),
        HELD_S,
        "; ".join(_held(row) for row in rows),
        "".join(f"; blocker {lock_holders.describe(row)}" for row in blockers),
    )


def _held(row: dict[str, Any]) -> str:
    return (
        f"pid={row['pid']} networks={row['networks']} xact_age={row['xact_age']}s "
        f"state={row['state']} wait={row['wait_event_type']}/{row['wait_event']} "
        f"blocked_by={row['blockers']}"
    )


async def _read(db: Database) -> tuple[list, list]:
    async with db.connection() as conn, conn.transaction():
        await conn.execute(f"SET LOCAL statement_timeout='{lock_holders.STATEMENT_TIMEOUT}'")
        rows = await (await conn.execute(SAMPLE, (HELD_S,))).fetchall()
        return rows, await lock_holders.blocking(conn, rows, [row["pid"] for row in rows])
