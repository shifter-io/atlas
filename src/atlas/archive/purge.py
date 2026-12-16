"""Delete an archived day from the database, only when it still matches its manifest.

In this order (ARCHIVE-PURGE-LOCK-1; detach.py says why no step waits in a parent's lock queue):
1. finalize the detaches an interrupted run left pending;
2. read-only: the day is due, and which of its daily partitions hold only the day's exported rows;
3. those partitions are detached concurrently (no ingest lock; reads and imports go on);
4. one short transaction under the ingest lock: the day's rows are selected again, the detached
   partitions are checked again and emptied (TRUNCATE), links from rows that stay (tape events,
   outages, other days' retries) to the day's batches are set NULL, the day's other facts are
   deleted by run within the day's run times, and every count must equal the manifest's row
   count, else everything rolls back (the emptied partitions keep their rows);
5. empty daily partitions up to the day and empty monthly ones of ended months are detached.
The empty detached tables are dropped in the gap between two builds (detach.drop_shells()).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

import psycopg
from psycopg import sql

from ..partitions import DAILY, RAW_DAYS, children
from ..storage import connect
from . import ArchiveError, detach
from .tables import BY_NAME, day_range, present, select_day

log = logging.getLogger(__name__)
INGEST_LOCK = 817452901  # storage.ingest's advisory lock: no import runs during a purge
_UNLINK = (
    "UPDATE test_events SET batch_id=NULL WHERE batch_id IN (SELECT batch_id FROM day_batches)",
    "UPDATE outages SET batch_id=NULL WHERE batch_id IN (SELECT batch_id FROM day_batches)",
    "UPDATE test_batches SET retry_of=NULL WHERE retry_of IN (SELECT batch_id FROM day_batches) "
    "AND batch_id NOT IN (SELECT batch_id FROM day_batches)",
)
_BY_RUN = ("calculation_roles", "estimated_hours", "run_enrichments")
# Runs whose buckets can lie outside the day's partition (they cross a midnight).
_SPILL = "(d.started_at<%(lo)s+interval '1 hour' OR d.finished_at>=%(hi)s-interval '1 hour')"


def _delete(conn, statement: str, params: dict | None = None) -> int:
    return conn.execute(statement, params).rowcount


def _own(table: str, day: date) -> str:
    return f"{table}_{day:%Y_%m_%d}"


def _foreign(conn, name: str, params: dict) -> tuple[int, int]:
    """(rows, rows not of the day's runs or outside their bucket times) of a partition."""
    return conn.execute(
        sql.SQL(
            "SELECT count(*),count(*) FILTER (WHERE d.run_key IS NULL OR p.bucket_start<%(b_lo)s "
            "OR p.bucket_start>=%(b_hi)s) FROM {} p LEFT JOIN day_runs d USING(run_key)"
        ).format(sql.Identifier(name)),
        params,
    ).fetchone()


def _detachable(conn, day: date, params: dict) -> dict[str, list[str]]:
    """Step 2: the day's attached daily partitions that hold only the day's exported rows."""
    plan = {}
    for table in DAILY:
        own = _own(table, day)
        attached = own in [name for name, _, _ in children(conn, table)]
        if attached and not _foreign(conn, own, params)[1]:
            plan[table] = [own]
    return plan


def _empty_detached(conn, table: str, day: date, params: dict) -> int | None:
    """Step 4: empty the day's detached partition after checking it again; its row count."""
    own = _own(table, day)
    if own not in detach.detached(conn, table):
        return None
    total, foreign = _foreign(conn, own, params)
    if foreign:
        raise ArchiveError(f"{own} holds {foreign} rows that are not {day}'s archived rows")
    conn.execute(sql.SQL("TRUNCATE {}").format(sql.Identifier(own)))
    return total


def _purge_partitioned(conn, table: str, day: date, params: dict) -> int:
    emptied = _empty_detached(conn, table, day, params)
    spill = f" AND {_SPILL}" if emptied is not None else ""
    deleted = _delete(
        conn,
        f"DELETE FROM {table} t USING day_runs d WHERE t.run_key=d.run_key "
        f"AND t.bucket_start>=%(b_lo)s AND t.bucket_start<%(b_hi)s{spill}",
        params,
    )
    return deleted + (emptied or 0)


def _holds_rows(conn, name: str) -> bool:
    query = sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(name))
    return conn.execute(query).fetchone() is not None


def _empty_children(conn, table: str, day: date) -> list[str]:
    """The table's empty daily partitions up to the day, and empty monthly ones of months
    ended by then."""
    found = []
    for name, first, after in children(conn, table):
        daily = after - first == timedelta(days=1)
        if first > day or (not daily and after > day + timedelta(days=1)):
            continue
        if not _holds_rows(conn, name):
            found.append(name)
    return found


def _drop_empty(database, day: date, until: float) -> list[str]:
    """Step 5, after the day's rows went: detach the empty partitions; each must still be empty
    once detached. A lock or statement timeout or a deadlock here only leaves them for the next
    run (logged): the day itself is done, and a retry would find its rows gone."""
    try:
        with connect(database) as conn:
            plan = {table: _empty_children(conn, table, day) for table in DAILY}
        names = detach.detach(database, plan, until)
    except (psycopg.errors.OperationalError, detach.TimeOver) as exc:
        error = f"{type(exc).__name__}: {exc}"
        log.warning("archive: empty partitions up to %s left for the next run: %s", day, error)
        return []
    with connect(database) as conn:
        gone = [name for name in names if detach.dropped(conn, name)]
        full = [name for name in names if name not in gone and _holds_rows(conn, name)]
    if gone:  # a build gap's drop_shells dropped them (empty) before this check
        log.info("archive: already dropped, nothing to check: %s", ", ".join(gone))
    if full:  # nothing writes a day this old: never dropped, an operator re-attaches it
        raise ArchiveError(f"partitions detached as empty hold rows now, kept: {full}")
    return names


def _delete_facts(conn, day: date, params: dict) -> dict[str, int]:
    for statement in _UNLINK:
        conn.execute(statement)
    deleted = {}
    for name in _BY_RUN:
        if present(conn, BY_NAME[name]):
            deleted[name] = _delete(
                conn, f"DELETE FROM {name} t USING day_runs d WHERE t.run_key=d.run_key"
            )
    for table in DAILY:
        deleted[table] = _purge_partitioned(conn, table, day, params)
    deleted["batch_runs"] = _delete(
        conn, "DELETE FROM batch_runs WHERE batch_id IN (SELECT batch_id FROM day_batches)"
    )
    deleted["test_runs"] = _delete(
        conn, "DELETE FROM test_runs WHERE run_key IN (SELECT run_key FROM day_runs)"
    )
    deleted["test_batches"] = _delete(
        conn, "DELETE FROM test_batches WHERE batch_id IN (SELECT batch_id FROM day_batches)"
    )
    return deleted


def pending(conn, day: date, now: datetime) -> str | None:
    """Why the selected day cannot be deleted yet, or None when it is due.

    Due: none of its batches or batch runs is still open, and its last run end, batch end
    and estimated hour end are at least RAW_DAYS old, so no calculator window reads it.
    """
    row = conn.execute(
        "SELECT (SELECT count(*) FROM test_batches JOIN day_batches USING(batch_id) "
        "WHERE status IN ('scheduled','running'))+(SELECT count(*) FROM batch_runs "
        "JOIN day_batches USING(batch_id) WHERE status IN ('queued','running','uploading')),"
        "greatest((SELECT max(finished_at) FROM day_runs),"
        "(SELECT max(coalesce(r.finished_at,r.started_at)) FROM batch_runs r "
        "JOIN day_batches USING(batch_id)),(SELECT max(finished_at) FROM test_batches "
        "JOIN day_batches USING(batch_id)),(SELECT max((e.day+(e.hour+1)*interval '1 hour') "
        "AT TIME ZONE 'UTC') FROM estimated_hours e JOIN day_runs USING(run_key)))"
    ).fetchone()
    if row[0]:
        return f"{row[0]} batches or batch runs of the day are still open"
    last = max(day_range(day)[1], row[1] or day_range(day)[1])
    if last + timedelta(days=RAW_DAYS) > now:
        return f"rows of the day end at {last.isoformat()}, less than {RAW_DAYS} days ago"
    return None


def _short_transaction(database, day, expected, now, lock_timeout) -> dict[str, int]:
    """Step 4, under the ingest lock: the deletes and the manifest's counts, all or nothing."""
    with connect(database) as conn:
        conn.execute(sql.SQL("SET LOCAL lock_timeout={}").format(sql.Literal(lock_timeout)))
        conn.execute("SET LOCAL statement_timeout=0")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (INGEST_LOCK,))
        params = select_day(conn, day)
        reason = pending(conn, day, now)
        if reason:
            raise ArchiveError(f"{day} is not due: {reason}")
        waiting = [name for table in DAILY for name in detach.pending(conn, table, day)]
        if waiting:  # its rows would hide from the foreign keys' checks
            raise ArchiveError(f"partitions are still pending detach: {waiting}")
        deleted = _delete_facts(conn, day, params)
        differ = {
            name: {"archived": expected.get(name, 0), "deleted": deleted.get(name, 0)}
            for name in sorted(set(expected) | set(deleted))
            if deleted.get(name, 0) != expected.get(name, 0)
        }
        if differ:  # raising rolls the transaction back
            raise ArchiveError(f"{day} changed since it was archived: {differ}")
    return deleted


def purge_day(
    database,
    day: date,
    manifest: dict,
    now: datetime,
    *,
    lock_timeout: str = "60s",
    until: float | None = None,
) -> dict:
    """Delete the day's facts; returns the deleted rows per table, the day's detached partitions
    and the empty partitions detached (dropped_partitions; dropped in the next build gap).

    Raises ArchiveError (nothing deleted) when the manifest is of another day, the day is not
    due, or a table's rows differ in number from the manifest's. A lock or statement timeout
    (psycopg's) leaves the work done so far, which the next call continues. `until`: the
    monotonic moment the detach waits end by (detach.deadline() by default).
    """
    if manifest.get("day") != day.isoformat():
        raise ArchiveError(f"the manifest is not of {day}")
    expected = {t["name"]: t["rows"] for t in manifest["tables"] if t["role"] == "fact"}
    until = detach.deadline() if until is None else until
    finalized = detach.finalize(database, day, until)
    with connect(database) as conn:
        params = select_day(conn, day)
        reason = pending(conn, day, now)
        if reason:
            raise ArchiveError(f"{day} is not due: {reason}")
        plan = _detachable(conn, day, params)
    detached = detach.detach(database, plan, until)
    deleted = _short_transaction(database, day, expected, now, lock_timeout)
    return {
        "day": day.isoformat(),
        "deleted": deleted,
        "finalized": finalized,
        "detached": detached,
        "dropped_partitions": _drop_empty(database, day, until),
    }
