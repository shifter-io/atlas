"""CALC-MIDNIGHT-2: the calculate job creates the raw tables' next partitions before each build;
their locks are in test_partitions_attach.py (PART-ATTACH-1)."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg

from atlas import storage_ingest
from atlas.calculated import run_lock
from atlas.orchestrator import jobs, partitions_ahead
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

NOW = datetime(2031, 3, 10, 12, tzinfo=UTC)  # far from today: no test or clock made these
# Each partition's name and bounds, as PostgreSQL stores them.
BOUNDS = (
    "SELECT c.relname, m[1]::timestamptz, m[2]::timestamptz FROM pg_class c, "
    "regexp_match(pg_get_expr(c.relpartbound, c.oid), "
    "'FROM \\(''([^'']+)''\\) TO \\(''([^'']+)''\\)') m WHERE c.relname = ANY(%s)"
)


def ensure(database, now=NOW):
    with connect(database) as conn:
        conn.autocommit = True
        return partitions_ahead.ensure(conn, now)


def test_the_next_seven_days_are_created_once_as_an_upload_would(database):
    days = [NOW + timedelta(days=n) for n in range(1, 8)]
    runs = [SimpleNamespace(bucket_rows=[day], geo_rows=[(day,)]) for day in days]
    upload = storage_ingest.missing(runs, set())  # what an upload of those days would create
    names = sorted(name for _, name, _, _ in upload)
    assert len(names) == 21 and "run_geo_buckets_2031_03_17" in names
    result = ensure(database)
    assert sorted(result["partitions_created"]) == names
    assert result["partitions_missed"] == []
    with connect(database) as conn:
        made = conn.execute(BOUNDS, (names,)).fetchall()
    assert sorted(made) == sorted((name, start, end) for _, name, start, end in upload)
    assert ensure(database) == {"partitions_created": [], "partitions_missed": []}


def test_the_next_months_test_events_from_the_25th(database):
    before = ensure(database, NOW.replace(day=24))["partitions_created"]
    assert not [name for name in before if name.startswith("test_events")]
    created = ensure(database, NOW.replace(day=25))["partitions_created"]
    assert "test_events_2031_04" in created and "run_buckets_2031_04_01" in created


def test_partitions_are_created_while_a_calculation_runs(database):
    with connect(database) as calculation:
        calculation.execute("SELECT pg_advisory_lock(%s)", (run_lock.KEY,))
        calculation.execute("SELECT count(*) FROM run_buckets")
        result = ensure(database)
    assert len(result["partitions_created"]) == 21 and result["partitions_missed"] == []


async def test_a_held_parent_times_out_and_the_build_still_starts(
    database, db, monkeypatch, caplog
):
    async def fake(argv, limit_s):  # a stand-in for the subprocess
        return {"snapshot_id": "s1", "as_of": "now"}

    monkeypatch.setattr(jobs, "run_calculation", fake)
    holder = connect(database)  # the lock an open ANALYZE or DETACH of run_buckets holds
    holder.execute("LOCK TABLE ONLY run_buckets IN SHARE UPDATE EXCLUSIVE MODE")
    try:
        with caplog.at_level(logging.WARNING, logger=partitions_ahead.__name__):
            result = await jobs.calculate(db, database, "m.toml")
    finally:
        holder.close()
    assert result["snapshot_id"] == "s1"
    missed, created = result["partitions_missed"], result["partitions_created"]
    assert len(missed) == 7 and all(name.startswith("run_buckets_") for name in missed)
    assert not [name for name in created if name.startswith("run_buckets_")]
    assert len([name for name in created if not name.startswith("test_events")]) == 14
    assert len([r for r in caplog.records if "not created ahead" in r.getMessage()]) == 1


def test_another_database_error_never_stops_the_build(database, monkeypatch):
    def refused(conn, now):
        raise psycopg.errors.InsufficientPrivilege("must be owner of table run_buckets")

    monkeypatch.setattr(partitions_ahead, "ensure", refused)
    assert partitions_ahead.ensure_file(database, NOW) == {
        "partitions_created": [],
        "partitions_missed": [],
        "partitions_error": "InsufficientPrivilege",
    }
