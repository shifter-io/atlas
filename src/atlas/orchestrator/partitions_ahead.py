"""CALC-MIDNIGHT-2: the raw tables' partitions of the next days exist before a calculation starts.

An upload that needs a new day's partition creates it (storage._create_partitions), and creating
one takes its parent's ACCESS EXCLUSIVE lock: behind a build's long read transaction (ACCESS SHARE
on the parents) every upload of the new day waited, from midnight until the build ended. The gap
the calculate job leaves between two builds is the one moment no build reads the parents, so the
job creates there, before it starts the next build, the daily partitions of the UTC days
AHEAD_DAYS from now, and from the NEXT_MONTH_FROM_DAY'th of a month the next month's test_events
partition (Database.ensure_partition creates the current month's):

- each table in a transaction of its own that waits at most LOCK_TIMEOUT for each lock, so a
  build starts at most a few such waits later and never queues behind this for long;
- in an upload's lock order: the ingest lock exclusive, then the parent (partitions.creation),
  so it never deadlocks with an import, with partitions.partition's names and bounds;
- only when one is missing (one lookup otherwise, no lock), and never while a calculation holds
  its run lock (run_lock.KEY): its read transaction holds the parents anyway.

A lock timeout is no error: the build starts, the names are logged once and returned as missed,
and the next gap tries again (2 days ahead: one success a day is enough). Any other database error
is logged by type and the build starts too: the upload path still creates a missing partition.

The same gap drops the archive's empty detached partitions (archive.detach.drop_shells,
ARCHIVE-PURGE-LOCK-1): dropping one takes ACCESS EXCLUSIVE on the tables its foreign keys
reference (test_runs), which a build reads; same lock order and LOCK_TIMEOUT, never an error.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from .. import partitions, storage
from ..archive import detach
from ..calculated.run_lock import KEY as CALCULATION_KEY

log = logging.getLogger(__name__)
AHEAD_DAYS = (1, 2)
LOCK_TIMEOUT = "5s"
NEXT_MONTH_FROM_DAY = 25
FOUND = "SELECT n FROM unnest(%s::text[]) n WHERE to_regclass(n) IS NOT NULL"
# A session advisory lock on one bigint key under 2**32 shows as classid 0, objid key, objsubid 1.
CALCULATING = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted "
    "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
    "AND classid=0 AND objid=%s::oid AND objsubid=1)"
)


def wanted(now: datetime) -> list[tuple[str, list[datetime]]]:
    """(table, moments) whose partitions should exist before a calculation that starts now."""
    days = [now + timedelta(days=n) for n in AHEAD_DAYS]
    tables = [(table, days) for table in partitions.DAILY]
    if now.astimezone(UTC).day >= NEXT_MONTH_FROM_DAY:
        tables.append(("test_events", [partitions.month_bounds(now)[1]]))
    return tables


def missing(conn, table: str, moments: list[datetime]) -> list[str]:
    """The names partition() would create for the moments: the month's partition when it exists,
    else the day's (partitions.holder, as storage_ingest.missing)."""
    pairs = [(partitions.monthly(table, m)[0], partitions.holder(table, m, ())[0]) for m in moments]
    names = sorted({name for pair in pairs for name in pair})
    found = {n for (n,) in conn.execute(FOUND, (names,)).fetchall()}
    return sorted({partitions.holder(table, m, found)[0] for m in moments} - found)


def _create(conn, table: str, moments: list[datetime]) -> list[str]:
    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (LOCK_TIMEOUT,))
        conn.execute(f"SELECT pg_advisory_xact_lock({storage.INGEST_LOCK})")
        made = [partitions.partition(conn, table, moment) for moment in moments]
    return [name for name in made if name]


def ensure(conn, now: datetime) -> dict[str, list[str]]:
    """Create the partitions wanted(now) that are missing, over conn (autocommit):
    {"partitions_created": names, "partitions_missed": names that hit the lock timeout}."""
    created: list[str] = []
    missed: list[str] = []
    if conn.execute(CALCULATING, (CALCULATION_KEY,)).fetchone()[0]:
        return {"partitions_created": created, "partitions_missed": missed}
    for table, moments in wanted(now):
        if not missing(conn, table, moments):
            continue
        try:
            created += _create(conn, table, moments)
        except psycopg.errors.LockNotAvailable:
            missed += missing(conn, table, moments)
    if missed:
        log.warning(
            "partitions not created ahead (a lock stayed held over %s; the next gap tries "
            "again): %s",
            LOCK_TIMEOUT,
            ", ".join(missed),
        )
    return {"partitions_created": created, "partitions_missed": missed} | detach.drop_shells(conn)


def ensure_file(credentials_file: str, now: datetime) -> dict[str, Any]:
    """ensure() over a connection of the orchestrator's own login, which owns the partitions."""
    try:
        with storage.connect(credentials_file) as conn:
            conn.autocommit = True
            return ensure(conn, now)
    except psycopg.Error as exc:  # boundary: never stops the build; type only (no DSN)
        error = type(exc).__name__
        log.warning("could not create the partitions ahead (%s); the build starts anyway", error)
        return {"partitions_created": [], "partitions_missed": [], "partitions_error": error}
