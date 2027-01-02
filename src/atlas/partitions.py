"""Range partitions of the raw tables, and how long raw rows stay in the database.

run_buckets, ip_observations and run_geo_buckets get one partition per UTC day
(`<table>_YYYY_MM_DD`), so the daily archive (atlas.archive) removes a day by dropping
it. A month that already has a monthly partition (`<table>_YYYY_MM`, created before daily
partitions) keeps using it until the archive has emptied and dropped it. test_events keeps
monthly partitions (the orchestrator's retention job drops them).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

from psycopg import sql
from psycopg.rows import tuple_row

from .storage_locks import INGEST_LOCK

RAW_DAYS = 30  # raw rows are kept this long; the calculator reads no further back
DAILY = ("run_buckets", "ip_observations", "run_geo_buckets")
LOCK_WAIT = "2s"  # the longest wait for each lock: over deadlock_timeout (1 s), when a plain
# autovacuum of a referenced table gives way
SET_WAIT = "SELECT set_config('lock_timeout', %s, true)"  # until the transaction ends
KEYS = {**dict.fromkeys(DAILY, "bucket_start"), "test_events": "at"}  # the partition columns
NAME = re.compile(r"(?P<y>\d{4})_(?P<m>\d{2})(?:_(?P<d>\d{2}))?")


def month_bounds(moment: datetime) -> tuple[datetime, datetime]:
    start = moment.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, (start + timedelta(days=32)).replace(day=1)


def partition(conn, table, moment, wait=LOCK_WAIT):
    """Create the partition of a range-partitioned table that holds this UTC moment, unless it
    exists. On an autocommit connection the creation is a transaction of its own; inside a
    transaction it is a savepoint, and the locks of creation() are held until that ends.
    Each is waited for at most `wait` (None: the session's lock_timeout), then
    psycopg.errors.LockNotAvailable and nothing is created.

    Daily for the DAILY tables unless that month has a monthly partition; monthly for the
    others (test_events, by `at`). A partition that exists costs one lookup and no lock.
    Returns the name of the partition it created, None when one already held the moment.
    """
    name, start, end = monthly(table, moment)
    if _exists(conn, name):
        return None
    if table in DAILY:
        start = moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        end, name = start + timedelta(days=1), f"{table}_{start:%Y_%m_%d}"
        if _exists(conn, name):
            return None
    with conn.transaction():
        before = conn.cursor(row_factory=tuple_row).execute(
            "SELECT current_setting('lock_timeout')"
        )
        (before,) = before.fetchone()
        conn.execute(SET_WAIT, (wait or before,))
        for query in creation(table, name, start, end):
            conn.execute(query)
        conn.execute(SET_WAIT, (before,))  # the caller's transaction goes on with its own
    return name


def monthly(table, moment):
    """The monthly partition of a table that holds this UTC moment: (name, start, end)."""
    start, end = month_bounds(moment)
    return f"{table}_{start:%Y_%m}", start, end


def holder(table, moment, existing):
    """(name, start, end) of the month's partition when it exists (or not DAILY), else the day's."""
    name, start, end = monthly(table, moment)
    if name in existing or table not in DAILY:
        return name, start, end
    start = moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return f"{table}_{start:%Y_%m_%d}", start, start + timedelta(days=1)


# One partition, made beside open reads and writes of its parent (PART-ATTACH-1). LIKE leaves out
# what ATTACH adds itself: the indexes, the foreign keys and an identity (a table with one of its
# own is refused). The CHECK equal to the bounds spares ATTACH its validation scan. The name is
# looked up again under the parent's lock: a session that missed it before may remember that until
# it takes a table lock.
CREATE = """DO $$
DECLARE target regclass;
BEGIN
 IF to_regclass({name_text}) IS NOT NULL THEN RETURN; END IF;
 LOCK TABLE ONLY {table} IN SHARE UPDATE EXCLUSIVE MODE;
 IF to_regclass({name_text}) IS NOT NULL THEN RETURN; END IF;
 FOR target IN SELECT DISTINCT confrelid FROM pg_constraint
  WHERE conrelid=to_regclass({table_text}) AND contype='f' ORDER BY confrelid LOOP
  EXECUTE 'LOCK TABLE ' || target || ' IN SHARE ROW EXCLUSIVE MODE';
 END LOOP;
 CREATE TABLE {name} (LIKE {table} INCLUDING DEFAULTS INCLUDING GENERATED INCLUDING CONSTRAINTS
  INCLUDING STORAGE INCLUDING COMPRESSION,
  CONSTRAINT {bounds} CHECK ({key} >= {start} AND {key} < {end}));
 ALTER TABLE {table} ATTACH PARTITION {name} FOR VALUES FROM ({start}) TO ({end});
 ALTER TABLE {name} DROP CONSTRAINT {bounds};
END$$"""


def creation(table, name, start, end):
    """The statements that create one partition, to run in one transaction, which holds their
    locks until it ends. In this order:

    1. the ingest lock, exclusively (nothing to wait for when the transaction holds it already):
       creators go one at a time, and the later ones find the partition and skip it;
    2. SHARE UPDATE EXCLUSIVE on the parent, all that ATTACH takes there: reads (a build's) and
       inserts go on. It waits only for another ATTACH, a DETACH ... CONCURRENTLY or an ANALYZE;
    3. SHARE ROW EXCLUSIVE on the tables the foreign keys reference (test_runs, ...), which
       ATTACH takes to clone the keys: it stops their writers, never a reader. After the parent,
       as a DETACH ... CONCURRENTLY takes them (archive.detach), so the two never deadlock.

    CREATE TABLE ... PARTITION OF makes the same table under ACCESS EXCLUSIVE on the parent, which
    waits for every open reader and stops every new one. Only the lock_timeout in force
    bounds the waits: partition()'s, or the caller's own.
    """
    texts = {"name_text": sql.Literal(name), "table_text": sql.Literal(table)}
    names = {"table": table, "name": name, "bounds": f"{name}_bounds", "key": KEYS[table]}
    return (
        sql.SQL("SELECT pg_advisory_xact_lock({})").format(sql.Literal(INGEST_LOCK)),
        sql.SQL(CREATE).format(
            **texts,
            **{key: sql.Identifier(value) for key, value in names.items()},
            start=sql.Literal(start),
            end=sql.Literal(end),
        ),
    )


def _exists(conn, name):
    found = conn.cursor(row_factory=tuple_row).execute("SELECT to_regclass(%s)", (name,))
    return found.fetchone()[0] is not None


def children(conn, table) -> list[tuple[str, date, date]]:
    """The named partitions of a table: (name, first day, day after the last), oldest first.

    Partitions not named `<table>_YYYY_MM[_DD]` are left out.
    """
    rows = conn.cursor(row_factory=tuple_row).execute(
        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid "
        "WHERE i.inhparent=%s::regclass",
        (table,),
    )
    found = []
    for (name,) in rows.fetchall():
        match = NAME.fullmatch(name.removeprefix(f"{table}_"))
        if not name.startswith(f"{table}_") or not match:
            continue
        first = date(int(match["y"]), int(match["m"]), int(match["d"] or 1))
        if match["d"]:
            after = first + timedelta(days=1)
        else:
            after = (first + timedelta(days=32)).replace(day=1)
        found.append((name, first, after))
    return sorted(found, key=lambda item: item[1])
