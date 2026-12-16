"""ARCHIVE-PURGE-LOCK-1: a day's partitions leave their parents without waiting in a lock queue.

Dropping an attached partition takes ACCESS EXCLUSIVE on its parent, which waits for every open
transaction that read the parent (a build reads them for 75-100 minutes, back to back) and stops
every new reader and import behind it. `ALTER TABLE … DETACH PARTITION … CONCURRENTLY` instead:
- takes SHARE UPDATE EXCLUSIVE on the parent and the partition, marks it pending and commits;
- waits, holding no lock, for the transactions that held a lock on the parent then (reads and
  imports go on meanwhile);
- in a second transaction takes ACCESS EXCLUSIVE on the partition only, and gives the detached
  table foreign-key triggers of its own on the tables it references (SHARE ROW EXCLUSIVE there:
  test_runs, and enrichment_locations/networks for run_geo_buckets; it waits seconds for imports
  writing them).
It runs on an autocommit connection (never in a transaction block), one per parent at a time
(PostgreSQL keeps one pending detach per parent): the parents are detached in parallel so all
wait for the same transactions. An interrupted detach stays pending; finalize() completes it.

A detached table keeps its foreign keys: dropping it removes their triggers under ACCESS EXCLUSIVE
on test_runs, which a build reads. So the purge only empties it (TRUNCATE, in its short
transaction) and drop_shells() drops the empty ones in the gap between two builds.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime

import psycopg
from psycopg import sql

from ..partitions import DAILY, NAME
from ..storage import INGEST_LOCK, connect
from . import ArchiveError

log = logging.getLogger(__name__)
BUDGET_S = 3 * 3600 + 20 * 60  # a run's detach waits end by then: 00:40Z + 3 h 20 min = 04:00Z
SHELL_LOCK_TIMEOUT = "5s"
PENDING = (
    "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid "
    "WHERE i.inhparent=%s::regclass AND i.inhdetachpending ORDER BY c.relname"
)
# Plain tables of the current schema named like a DAILY table's partition that are no partition.
DETACHED = (
    "SELECT c.relname FROM pg_class c WHERE c.relkind='r' AND NOT c.relispartition "
    "AND c.relnamespace=current_schema()::regnamespace AND c.relname LIKE %s ORDER BY c.relname"
)


class TimeOver(ArchiveError):
    """The run's time for detaching partitions is over; nothing was started."""


def deadline() -> float:
    """The monotonic moment a run's waits must end by."""
    return time.monotonic() + BUDGET_S


def first_day(table: str, name: str) -> date | None:
    """The first day of `<table>_YYYY_MM[_DD]`, None for any other name."""
    match = NAME.fullmatch(name.removeprefix(f"{table}_"))
    if not name.startswith(f"{table}_") or not match:
        return None
    return date(int(match["y"]), int(match["m"]), int(match["d"] or 1))


def detached(conn, table: str) -> list[str]:
    """The table's detached partitions (empty or not): plain tables named as its partitions."""
    rows = conn.execute(DETACHED, (f"{table}\\_%",)).fetchall()
    return [name for (name,) in rows if first_day(table, name)]


def pending(conn, table: str, day: date) -> list[str]:
    """The table's partitions left pending detach, of days up to `day`."""
    rows = conn.execute(PENDING, (table,)).fetchall()
    return [name for (name,) in rows if (first_day(table, name) or day.max) <= day]


def dropped(conn, name: str) -> bool:
    """ARCHIVE-PURGE-LOCK-2: whether the table no longer exists, because drop_shells dropped it in
    a build gap. Every step that names a detached or detach-pending table asks first (to_regclass
    takes no lock) and skips a table that is gone."""
    return conn.execute("SELECT to_regclass(quote_ident(%s)) IS NULL", (name,)).fetchone()[0]


def _session(database, until: float):
    """An autocommit session whose statements wait for no lock timeout, only until `until`."""
    left = int((until - time.monotonic()) * 1000)
    if left < 1000:
        raise TimeOver("the run's time for detaching partitions is over")
    conn = connect(database)
    conn.autocommit = True
    conn.execute("SET lock_timeout=0")
    conn.execute(sql.SQL("SET statement_timeout={}").format(sql.Literal(left)))
    return conn


def finalize(database, day: date, until: float) -> list[str]:
    """Complete the detaches an interrupted run left pending (one after another: each waits for
    the snapshots older than itself, so two at once could wait for each other)."""
    done = []
    with _session(database, until) as conn:
        for table in DAILY:
            for name in pending(conn, table, day):
                if _finalize_one(conn, table, name):
                    done.append(name)
    return done


def _finalize_one(conn, table: str, name: str) -> bool:
    """Finalize one pending detach; False when drop_shells already dropped the table."""
    if dropped(conn, name):
        log.info("archive: %s already dropped, nothing to finalize", name)
        return False
    log.info("archive: finalizing the pending detach of %s", name)
    conn.execute(
        sql.SQL("ALTER TABLE {} DETACH PARTITION {} FINALIZE").format(
            sql.Identifier(table), sql.Identifier(name)
        )
    )
    log.info("archive: finalized %s", name)
    return True


def _detach_all(database, table: str, names: list[str], until: float) -> list[str]:
    with _session(database, until) as conn:
        for name in names:
            since = datetime.now(UTC).strftime("%H:%M:%SZ")
            log.info("archive: detach of %s pending since %s (waits for readers)", name, since)
            conn.execute(
                sql.SQL("ALTER TABLE {} DETACH PARTITION {} CONCURRENTLY").format(
                    sql.Identifier(table), sql.Identifier(name)
                )
            )
            log.info("archive: detached %s (pending since %s)", name, since)
    return names


def detach(database, plan: dict[str, list[str]], until: float) -> list[str]:
    """Detach plan's partitions ({parent: names}): the parents in parallel, each one's in order."""
    plan = {table: names for table, names in plan.items() if names}
    if not plan:
        return []
    with ThreadPoolExecutor(len(plan)) as pool:
        futures = [pool.submit(_detach_all, database, t, n, until) for t, n in plan.items()]
        return [name for future in futures for name in future.result()]


def _drop_if_empty(conn, name: str) -> bool:
    """Lock the detached table, then drop it when it is empty; whether it was dropped."""
    ident = sql.Identifier(name)
    conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(ident))
    if conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(ident)).fetchone():
        return False
    conn.execute(sql.SQL("DROP TABLE {}").format(ident))
    return True


def drop_shells(conn) -> dict[str, list[str]]:
    """Drop the empty detached partitions, in one transaction on `conn` (autocommit), in an
    import's lock order: the ingest lock exclusive, then each table, then what DROP takes (ACCESS
    EXCLUSIVE on the referenced tables), each lock waited for at most SHELL_LOCK_TIMEOUT. Only for
    the gap between two builds (partitions_ahead.ensure()). A table that holds rows is never
    dropped: it is reported (shells_kept). A lock timeout (or a deadlock, a cancel) drops none
    (shells_missed). Keys only when they name something."""
    names = [name for table in DAILY for name in detached(conn, table)]
    if not names:
        return {}
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (SHELL_LOCK_TIMEOUT,))
            conn.execute(f"SELECT pg_advisory_xact_lock({INGEST_LOCK})")
            done = {name: _drop_if_empty(conn, name) for name in names}
    except psycopg.errors.OperationalError as exc:  # LockNotAvailable, DeadlockDetected, ...
        log.warning(
            "archive: empty detached tables not dropped (%s, lock timeout %s; the next gap "
            "tries again): %s",
            type(exc).__name__,
            SHELL_LOCK_TIMEOUT,
            ", ".join(names),
        )
        return {"shells_missed": names}
    kept = [name for name, dropped in done.items() if not dropped]
    if kept:
        log.warning("archive: detached tables that hold rows are kept: %s", ", ".join(kept))
    found = {"shells_dropped": [name for name, dropped in done.items() if dropped]}
    found["shells_kept"] = kept
    return {key: value for key, value in found.items() if value}
