"""PART-ATTACH-1: a raw table's partition is attached beside its parent's open readers and writers,
equals one made with CREATE TABLE ... PARTITION OF, and a held lock is a missed partition."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg import sql
from storage_cases import wait_locks
from test_storage import measurement

from atlas import detect
from atlas.daily import audits
from atlas.orchestrator import partitions_ahead
from atlas.orchestrator.db import Database
from atlas.partitions import DAILY, KEYS, children, creation, holder, partition
from atlas.storage import INGEST_LOCK, connect, ingest

pytest_plugins = ["test_storage"]

NOW = datetime(2031, 3, 10, 12, tzinfo=UTC)  # far from today: no test or clock made these
TODAY = f"run_buckets_{NOW:%Y_%m_%d}"
AHEAD = [f"{NOW + timedelta(days=n):%Y_%m_%d}" for n in range(1, 8)]
BUCKET = (
    "INSERT INTO run_buckets(bucket_start,run_key,completed,successes,response_body_bytes,errors,"
    "status_codes,histogram_steps,histogram_counts) VALUES (%s,%s,0,0,0,'{}','{}','{}','{}')"
)
WAITING = (
    "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation=%s::regclass "
    "AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"
)
# What PostgreSQL's catalog holds of one partition (%(name)s), but its own object numbers.
CATALOG = {
    "table": "SELECT relname,relkind,relpersistence,relispartition,pg_get_expr(relpartbound,oid),"
    "relowner::regrole::text,relacl::text,relchecks,relhasindex,relhastriggers,relreplident,"
    "reloptions,relam,reltablespace,relrowsecurity FROM pg_class WHERE oid=%(name)s::regclass",
    "columns": "SELECT attnum,attname,atttypid::regtype::text,atttypmod,attnotnull,attidentity,"
    "attgenerated,attstorage,attcompression,attislocal,attinhcount,attcollation,attacl::text,"
    "pg_get_expr(adbin,adrelid) FROM pg_attribute LEFT JOIN pg_attrdef ON adrelid=attrelid AND "
    "adnum=attnum WHERE attrelid=%(name)s::regclass AND attnum>0 ORDER BY attnum",
    "constraints": "SELECT c.conname,c.contype,pg_get_constraintdef(c.oid),c.conislocal,"
    "c.coninhcount,c.connoinherit,c.convalidated,p.conrelid::regclass::text,p.conname "
    "FROM pg_constraint c LEFT JOIN pg_constraint p ON p.oid=c.conparentid "
    "WHERE c.conrelid=%(name)s::regclass ORDER BY c.conname",
    "indexes": "SELECT pg_get_indexdef(indexrelid),indisprimary,indisunique,indisvalid,"
    "inhparent::regclass::text FROM pg_index LEFT JOIN pg_inherits ON inhrelid=indexrelid "
    "WHERE indrelid=%(name)s::regclass ORDER BY 1",
    "triggers": "SELECT tgrelid::regclass::text,tgfoid::regproc::text,tgtype,tgenabled,"
    "tgisinternal,tgparentid<>0,conname FROM pg_trigger t LEFT JOIN pg_constraint c "
    "ON c.oid=t.tgconstraint WHERE %(name)s::regclass IN (tgrelid,tgconstrrelid) ORDER BY 1,2,7",
    "parent": "SELECT inhparent::regclass::text,inhseqno,inhdetachpending FROM pg_inherits "
    "WHERE inhrelid=%(name)s::regclass",
}


def catalog(conn, name):
    return {k: conn.execute(query, {"name": name}).fetchall() for k, query in CATALOG.items()}


@pytest.mark.parametrize("table", KEYS)
def test_an_attached_partition_equals_one_created_as_partition_of(database, table):
    name, start, end = holder(table, NOW, ())
    with connect(database) as conn:  # a grant that every new table of this login gets
        conn.execute("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO pg_monitor")
    with connect(database) as conn:
        conn.execute(
            sql.SQL("CREATE TABLE {} PARTITION OF {} FOR VALUES FROM ({}) TO ({})").format(
                sql.Identifier(name), sql.Identifier(table), sql.Literal(start), sql.Literal(end)
            )
        )
        expected = catalog(conn, name)
        conn.rollback()
        notices = []
        conn.add_notice_handler(lambda notice: notices.append(notice.message_primary))
        conn.execute("SET client_min_messages=debug1")
        assert partition(conn, table, NOW) == name
        conn.execute("RESET client_min_messages")
        assert catalog(conn, name) == expected
    assert "pg_monitor" in expected["table"][0][6]
    assert expected["indexes"] and expected["triggers"] and expected["constraints"]
    # The CHECK equal to the bounds spared ATTACH its validation scan.
    assert [m for m in notices if f'"{name}" is implied by existing constraints' in m]


@pytest.fixture
async def run_key(database, tmp_path):
    """A stored run, and NOW's partition of run_buckets for its buckets."""
    key = ingest(await measurement(tmp_path / "run"), database)["run_key"]
    with connect(database) as conn:
        partition(conn, "run_buckets", NOW)
    return key


def ensure(database):
    with connect(database) as conn:
        conn.autocommit = True
        return partitions_ahead.ensure(conn, NOW)


def test_each_lock_is_waited_for_at_most_2_s(database, monkeypatch):
    waits, execute = set(), psycopg.Connection.execute

    def recorded(conn, query, *args, **kwargs):
        text = query if isinstance(query, str) else query.as_string(conn)
        for lock in ("pg_advisory_xact_lock", "ATTACH PARTITION"):
            if lock in text:
                wait = execute(conn, "SELECT current_setting('lock_timeout')").fetchone()[0]
                waits.add((lock, wait))
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", recorded)
    ensure(database)
    assert waits == {("pg_advisory_xact_lock", "2s"), ("ATTACH PARTITION", "2s")}


def test_the_callers_own_lock_timeout_is_back_after_a_creation(database):
    with connect(database) as conn:
        conn.execute("SET lock_timeout='7s'")
        assert partition(conn, "test_events", NOW)
        assert partition(conn, "run_buckets", NOW, wait=None)
        assert conn.execute("SELECT current_setting('lock_timeout')").fetchone()[0] == "7s"


def test_a_creator_that_remembers_the_partition_as_missing_finds_it(database):
    """A warm session: it looked the name up, then waited while another created it."""
    _, start, end = holder("run_buckets", NOW, ())
    with connect(database) as first, connect(database) as second:
        assert second.execute("SELECT to_regclass(%s)", (TODAY,)).fetchone()[0] is None
        assert partition(first, "run_buckets", NOW) == TODAY
        with ThreadPoolExecutor(1) as pool:

            def create():
                for query in creation("run_buckets", TODAY, start, end):
                    second.execute(query)

            creator = pool.submit(create)
            assert wait_locks(database, INGEST_LOCK, 2) == 2  # one held, one waiting
            first.commit()
            creator.result(timeout=60)
        second.commit()
        assert [name for name, _, _ in children(second, "run_buckets")] == [TODAY]


def names(tables):
    return sorted(f"{table}_{day}" for table in tables for day in AHEAD)


def test_partitions_are_created_beside_an_open_reader_and_an_open_insert(database, run_key):
    read = "SELECT (SELECT count(*) FROM run_buckets),(SELECT count(*) FROM ip_observations),"
    read += "(SELECT count(*) FROM run_geo_buckets),(SELECT count(*) FROM test_runs)"
    with connect(database) as build, connect(database) as writer:
        build.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        seen = build.execute(read).fetchone()
        writer.execute(BUCKET, (NOW, run_key))
        result = ensure(database)
        assert sorted(result["partitions_created"]) == names(DAILY)
        assert result["partitions_missed"] == []
        writer.execute(BUCKET, (NOW + timedelta(days=7), run_key))  # into a new one
        writer.commit()
        assert build.execute(read).fetchone() == seen


def until_waiting(database, relation):
    with connect(database) as conn:
        conn.autocommit = True
        for _ in range(3000):
            if conn.execute(WAITING, (relation,)).fetchone()[0]:
                return
            time.sleep(0.01)
    raise AssertionError(f"nobody waited for {relation}")


@contextmanager
def statement(database, query):
    """An open transaction that ran query."""
    with connect(database) as conn:
        conn.execute(query)
        yield
        conn.rollback()


def _detach(database):
    with connect(database) as conn:
        conn.autocommit = True
        conn.execute(f"ALTER TABLE run_buckets DETACH PARTITION {TODAY} CONCURRENTLY")


@contextmanager
def detaching(database, read, waits_for):
    """A DETACH ... CONCURRENTLY of TODAY stopped by an open reader, until it waits."""
    with ThreadPoolExecutor(1) as pool:
        with statement(database, read):
            detach = pool.submit(_detach, database)
            until_waiting_backend(database, waits_for)
            yield
            assert not detach.done()
        detach.result(timeout=60)


def until_waiting_backend(database, event):
    """Until the DETACH's session waits for this lock event (pg_stat_activity)."""
    with connect(database) as conn:
        conn.autocommit = True
        for _ in range(3000):
            if conn.execute(
                "SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
                "AND pid<>pg_backend_pid() AND query LIKE 'ALTER TABLE%%DETACH%%' "
                "AND wait_event_type='Lock' AND wait_event=%s",
                (event,),
            ).fetchone():
                return
            time.sleep(0.01)
    raise AssertionError("the detach never waited")


def held_detach(database):
    # Its reader read the partition alone: the detach passes its wait for the parent's readers and
    # waits for the partition's lock, holding SHARE UPDATE EXCLUSIVE on the parent.
    return detaching(database, f"SELECT count(*) FROM {TODAY}", "relation")


@pytest.mark.parametrize(
    ("holding", "waits_for", "missed"),
    [
        (lambda db: statement(db, "ANALYZE run_buckets"), "run_buckets", ("run_buckets",)),
        (held_detach, "run_buckets", ("run_buckets",)),
        (
            lambda db: statement(db, "LOCK TABLE test_runs IN SHARE UPDATE EXCLUSIVE MODE"),
            "test_runs",
            DAILY,
        ),
    ],
    ids=["analyze", "detach", "test_runs"],
)
def test_a_held_lock_is_a_missed_partition_and_blocks_nobody(
    database, run_key, holding, waits_for, missed
):
    with connect(database) as conn:
        partition(conn, "run_buckets", NOW - timedelta(days=1))  # the detach locks NOW's alone
    with ThreadPoolExecutor(1) as pool, holding(database):
        creator = pool.submit(ensure, database)
        until_waiting(database, waits_for)
        with connect(database) as other:  # a reader and a writer go on while it waits
            other.execute("SET lock_timeout='500ms'")
            other.execute("SELECT count(*) FROM test_runs").fetchone()
            other.execute(
                "SELECT count(*) FROM run_buckets WHERE bucket_start<%s", (NOW - timedelta(days=1),)
            ).fetchone()
            other.execute(BUCKET, (NOW - timedelta(days=1), run_key))
            if waits_for != "test_runs":  # it locks no referenced table before the parent
                other.execute("LOCK TABLE test_runs IN ROW EXCLUSIVE MODE")
        result = creator.result(timeout=60)  # the lock is still held
    assert sorted(result["partitions_missed"]) == names(missed)
    created = names(table for table in DAILY if table not in missed)
    assert sorted(result["partitions_created"]) == created
    assert sorted(ensure(database)["partitions_created"]) == names(missed)  # the next try


def test_partitions_are_created_while_a_detach_waits_for_a_reader(database, run_key):
    """The archive's purge behind a build: pending for hours, it holds no lock on the parent."""
    with detaching(database, "SELECT count(*) FROM run_buckets", "virtualxid"):
        assert sorted(ensure(database)["partitions_created"]) == names(DAILY)
    with connect(database) as conn:
        assert TODAY not in [name for name, _, _ in children(conn, "run_buckets")]


def test_a_detach_behind_a_waiting_creator_finishes_after_it(database, run_key):
    """The other way round: the creator holds the parent and waits for test_runs, the detach waits
    for the parent. Both take the parent first, so both finish."""
    _, start, end = holder("run_buckets", NOW + timedelta(days=1), ())
    name = f"run_buckets_{AHEAD[0]}"

    def create():
        with connect(database) as conn:  # no lock timeout: it waits until the lock is free
            for query in creation("run_buckets", name, start, end):
                conn.execute(query)

    with ThreadPoolExecutor(2) as pool:
        with statement(database, "LOCK TABLE test_runs IN SHARE UPDATE EXCLUSIVE MODE"):
            creator = pool.submit(create)
            until_waiting(database, "test_runs")
            detach = pool.submit(_detach, database)
            until_waiting(database, "run_buckets")
        creator.result(timeout=60)
        detach.result(timeout=60)
    with connect(database) as conn:
        found = [name for name, _, _ in children(conn, "run_buckets")]
    assert name in found and TODAY not in found


@contextmanager
def ingest_lock_held(database):
    """An import that stays open: a creator of a missing partition waits for it."""
    with statement(database, f"SELECT pg_advisory_xact_lock_shared({INGEST_LOCK})"):
        yield


def events_partition(database):
    with connect(database) as conn:
        return conn.execute("SELECT to_regclass('test_events_2031_03')").fetchone()[0]


async def test_ensure_partition_gives_up_on_a_held_ingest_lock_and_asks_again(database):
    db = Database(database)
    try:
        with ingest_lock_held(database), pytest.raises(psycopg.errors.LockNotAvailable):
            await db.ensure_partition("test_events", NOW)
        assert events_partition(database) is None
        await db.ensure_partition("test_events", NOW)  # the failure is not remembered as made
    finally:
        await db.close()
    assert events_partition(database)


def test_detect_gives_up_on_a_held_ingest_lock_and_keeps_its_watermark(database):
    mark = "SELECT count(*) FROM settings WHERE key=%s"
    with ingest_lock_held(database), pytest.raises(psycopg.errors.LockNotAvailable):
        with connect(database) as conn:
            detect.detect(conn, NOW)
    with connect(database) as conn:
        assert conn.execute(mark, (detect.WATERMARK,)).fetchone()[0] == 0
        assert detect.detect(conn, NOW) == 0  # the next minute's run
        assert conn.execute(mark, (detect.WATERMARK,)).fetchone()[0] == 1
    assert events_partition(database)


def test_the_audits_give_up_on_a_held_ingest_lock(database, run_key, monkeypatch):
    """daily.ingest._audit reports the error as the hour's audit_issue (test_daily_audits.py)."""
    monkeypatch.setattr(detect, "country_rule", lambda: None)  # every country counts
    with connect(database) as conn:
        (run_id,) = conn.execute(
            "SELECT run_id::text FROM test_runs WHERE run_key=%s", (run_key,)
        ).fetchone()
    tested = {run_id: ("DE", "fra1")}
    with ingest_lock_held(database), pytest.raises(psycopg.errors.LockNotAvailable):
        with connect(database) as conn:
            audits.audit(conn, tested, NOW, NOW)
    assert events_partition(database) is None
    with connect(database) as conn:
        audits.audit(conn, tested, NOW, NOW)
    assert events_partition(database)
