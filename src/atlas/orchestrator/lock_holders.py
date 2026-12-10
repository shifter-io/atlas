"""An upload import's lock timeout, logged with its stage and, once per SPACING seconds, who held
that stage's advisory lock (INGEST-LOCK-LOG-1).

The snapshot reads pg_locks and pg_stat_activity over a connection of the orchestrator's pool (the
import's own is aborted), in a task of its own: the 503 never waits for it. It is bounded (ROWS
rows, a STATEMENT_TIMEOUT statement, SECONDS in all) and quiet: a failure logs one line. Each
session also shows what it waits on (wait_event_type, wait_event) and the pids blocking it, and
each blocking pid gets a line of its own from the same connection (INGEST-LOCK-LOG-3).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import psycopg

from .. import storage_locks

log = logging.getLogger(__name__)

SPACING, SECONDS, ROWS = 10.0, 5.0, 10
STATEMENT_TIMEOUT = "2s"
# The sessions holding or awaiting the advisory lock storage_locks.attach names: classid and
# objsubid, then its keys (one number each, or hashtext()'s arguments, as storage takes them).
# pg_blocking_pids() takes the lock manager's state: it runs only on the ROWS rows kept.
HOLDERS = (
    "SELECT h.*,pg_blocking_pids(h.pid) blockers FROM (SELECT l.pid,l.mode,l.granted,"
    "round(extract(epoch FROM now()-a.xact_start)) xact_age,a.state,a.wait_event_type,"
    "a.wait_event,a.application_name,left(a.query,120) query FROM pg_locks l "
    "LEFT JOIN pg_stat_activity a USING(pid) WHERE l.locktype='advisory' AND l.database="
    "(SELECT oid FROM pg_database WHERE datname=current_database()) AND l.classid=%s::oid "
    "AND l.objsubid=%s AND l.objid IN (SELECT (CASE WHEN %s THEN hashtext(k)::bigint "
    "ELSE k::bigint END & 4294967295)::oid FROM unnest(%s::text[]) k) "
    f"ORDER BY l.granted DESC,a.xact_start LIMIT {ROWS}) h ORDER BY h.granted DESC,h.xact_age DESC"
)
# The sessions of the blocking pids (ROWS at most), oldest transaction first.
BLOCKERS = (
    "SELECT pid,application_name,round(extract(epoch FROM now()-xact_start)) xact_age,state,"
    "wait_event_type,wait_event,left(query,120) query FROM pg_stat_activity WHERE pid=ANY(%s) "
    f"ORDER BY xact_start LIMIT {ROWS}"
)
_last = [-SPACING]  # monotonic time of the last snapshot
_tasks: set[asyncio.Task] = set()  # running snapshots, kept from the garbage collector


def timed_out(db: Any, batch_id: int, error: psycopg.Error, wait: str) -> None:
    """_timed_out, quietly (storage_locks): the 503 is answered whatever its logging does."""
    storage_locks.quietly(_timed_out, db, batch_id, error, wait)


def _timed_out(db: Any, batch_id: int, error: psycopg.Error, wait: str) -> None:
    """Log the timeout with its stage, then start the snapshot of its lock's holders."""
    stage = getattr(error, "ingest_stage", "unknown")
    statement = getattr(error, "ingest_statement", None)  # inside the write step
    named = f" statement={statement}" if statement else ""
    log.warning(
        "ingest of batch %s waited %s for a lock; retry stage=%s%s", batch_id, wait, stage, named
    )
    lock = getattr(error, "ingest_lock", None)
    if db is None or lock is None:
        return
    if time.monotonic() - _last[0] < SPACING:
        log.info("lock holders of batch %s: snapshot skipped (one per %.0fs)", batch_id, SPACING)
        return
    _last[0] = time.monotonic()
    task = asyncio.get_running_loop().create_task(_snapshot(db, batch_id, stage, lock))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _snapshot(db: Any, batch_id: int, stage: str, lock: tuple) -> None:
    try:
        rows, blockers = await asyncio.wait_for(_holders(db, lock), SECONDS)
    except (psycopg.Error, OSError, TimeoutError) as exc:
        log.info("lock holders of batch %s (%s): snapshot failed: %r", batch_id, stage, exc)
        return
    storage_locks.quietly(_logged, batch_id, stage, rows, blockers)


def _logged(batch_id: int, stage: str, rows: list, blockers: list) -> None:
    log.info("lock holders of batch %s (%s): %d sessions", batch_id, stage, len(rows))
    for row in rows:
        log.info(
            "lock holder of batch %s: pid=%s mode=%s granted=%s xact_age=%ss state=%s "
            "wait=%s/%s blocked_by=%s app=%s query=%r",
            batch_id,
            *(row[k] for k in ("pid", "mode", "granted", "xact_age", "state")),
            *(row[k] for k in ("wait_event_type", "wait_event", "blockers")),
            *(row[k] for k in ("application_name", "query")),
        )
    for row in blockers:
        log.info("lock blocker of batch %s: %s", batch_id, describe(row))


def describe(row: dict[str, Any]) -> str:
    """A blocking session's pid, app, transaction age, state, wait and query (BLOCKERS' row)."""
    return (
        f"pid={row['pid']} app={row['application_name']} xact_age={row['xact_age']}s "
        f"state={row['state']} wait={row['wait_event_type']}/{row['wait_event']} "
        f"query={row['query']!r}"
    )


async def blocking(conn: Any, rows: list[dict[str, Any]], listed=()) -> list[dict[str, Any]]:
    """BLOCKERS of the pids blocking rows' sessions, but those in listed; no query for none."""
    pids = sorted({pid for row in rows for pid in row["blockers"] or ()} - set(listed))
    if not pids:
        return []
    return await (await conn.execute(BLOCKERS, (pids,))).fetchall()


async def _holders(db: Any, lock: tuple) -> tuple[list, list]:
    async with db.connection() as conn, conn.transaction():
        await conn.execute(f"SET LOCAL statement_timeout='{STATEMENT_TIMEOUT}'")
        classid, objsubid, keys, hashed = lock
        cursor = await conn.execute(HOLDERS, (classid, objsubid, hashed, keys))
        rows = await cursor.fetchall()
        return rows, await blocking(conn, rows)
