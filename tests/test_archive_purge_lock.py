"""ARCHIVE-PURGE-LOCK-1: the purge detaches a day's partitions concurrently, so a long reader of
the parents (a build) neither blocks it nor is blocked by it; the empty detached tables are
dropped in the gap between two builds; a run stopped part-way is completed by the next."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from archive_job_cases import census_day, fake_bucket
from calculated_cases import lenient_policy
from psycopg.rows import dict_row
from test_archive import DAY, batch
from test_archive_job import LATER
from test_storage import measurement

from atlas.archive import ArchiveError, detach, job, purge
from atlas.archive.export import export_day, file_digests
from atlas.archive.job import run_due, store
from atlas.archive.purge import purge_day
from atlas.archive.spaces import Spaces
from atlas.calculated import fingerprints, incremental
from atlas.calculated.policy import load
from atlas.calculated.run_lock import KEY as CALCULATION_KEY
from atlas.orchestrator import partitions_ahead
from atlas.partitions import DAILY, children, partition
from atlas.storage import INGEST_LOCK, connect, ingest

pytest_plugins = ["test_storage"]

OWN = sorted(f"{table}_{DAY:%Y_%m_%d}" for table in DAILY)
GEO = f"run_geo_buckets_{DAY:%Y_%m_%d}"
READ = (
    "SELECT (SELECT count(*) FROM run_buckets),(SELECT count(*) FROM ip_observations),"
    "(SELECT count(*) FROM run_geo_buckets),(SELECT count(*) FROM test_runs)"
)
REFERENCED = (
    "SELECT (SELECT count(*) FROM test_runs),(SELECT count(*) FROM enrichment_locations),"
    "(SELECT count(*) FROM enrichment_networks)"
)


def until(predicate, seconds=30):
    end = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.1)


def state(database):
    """{name: 'attached' | 'pending' | 'detached' | None, rows} of the day's own partitions."""
    found = {}
    with connect(database) as conn:
        for name in OWN:
            row = conn.execute(
                "SELECT c.relispartition, i.inhdetachpending FROM pg_class c "
                "LEFT JOIN pg_inherits i ON i.inhrelid=c.oid WHERE c.oid=to_regclass(%s)",
                (name,),
            ).fetchone()
            if row is None:
                found[name] = None
                continue
            kind = "pending" if row[1] else "attached" if row[0] else "detached"
            rows = conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            found[name] = (kind, rows)
    return found


def reader(database, query):
    """A REPEATABLE READ transaction that has run query (and keeps its locks) and its answer."""
    conn = connect(database)
    conn.execute("SET statement_timeout='5s'")
    conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    return conn, conn.execute(query).fetchone()


def gap(database, now=None):
    with connect(database) as conn:
        conn.autocommit = True
        return partitions_ahead.ensure(conn, now or datetime.now(UTC))


def inputs(database, config, method_id, as_of):
    """A build's full-mode inputs, read in a new snapshot: the digest of all but the latest
    censuses (as read() hashes them), and those censuses."""
    with connect(database) as conn:
        conn.row_factory = dict_row
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        read = incremental.read(conn, config, method_id, as_of, "full")
    scheduled = dict(read.scheduled)
    census = scheduled.pop("census")
    scheduled["geo"] = [g.plain() for g in scheduled["geo"]]
    hashed = {"runs": read.runs, "observations": read.source.observations}
    hashed |= {"buckets": read.buckets, "release": read.release, "evidence": read.evidence}
    return fingerprints.of(hashed | {"scheduled": scheduled}), census


STALE = ("cities", "asns")  # a census's counts from its geo buckets, which a pending one hides


async def test_a_long_reader_neither_blocks_nor_is_blocked_by_the_purge(database, tmp_path):
    key = await census_day(database, tmp_path)
    _, manifest = export_day(database, DAY, tmp_path / "out")
    expected = {t["name"]: t["rows"] for t in manifest["tables"] if t["role"] == "fact"}
    config, method_id = load(lenient_policy(tmp_path))
    as_of = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    build = inputs(database, config, method_id, as_of)
    # A build's transaction: it read the parents and test_runs; another only test_runs and the
    # enrichment tables (the tables the detached partitions' foreign keys reference).
    parents, seen = reader(database, READ)
    referenced, _ = reader(database, REFERENCED)
    with ThreadPoolExecutor(1) as pool:
        purge = pool.submit(purge_day, database, DAY, manifest, LATER, lock_timeout="2s")
        try:
            until(lambda: all(s and s[0] == "pending" for s in state(database).values()))
            assert parents.execute(READ).fetchone() == seen  # the reader goes on, not blocked
            # A new snapshot (a build started now) reads the same inputs: the day is past
            # RAW_DAYS. Only the latest census of a product and country, read at any age,
            # loses the counts of its geo rows while they are pending: DAY's census here.
            digest, census = inputs(database, config, method_id, as_of)
            assert digest == build[0]
            assert [{k: v for k, v in c.items() if k not in STALE} for c in census] == [
                {k: v for k, v in c.items() if k not in STALE} for c in build[1]
            ]
            assert all(not c[k] for c in census for k in STALE)
            ingest(await measurement(tmp_path / "during"), database)  # an import commits
            await asyncio.sleep(1)
            assert not purge.done()  # the detach waits for the reader
        finally:  # the reader's transaction ends: the detach goes on (also after a failure)
            parents.rollback()
        purged = purge.result(timeout=60)
    assert sorted(purged["detached"]) == OWN and purged["finalized"] == []
    assert all(purged["deleted"].get(name, 0) == rows for name, rows in expected.items())
    assert state(database) == {name: ("detached", 0) for name in OWN}
    with connect(database) as conn:
        assert not conn.execute("SELECT 1 FROM test_runs WHERE run_key=%s", (key,)).fetchone()
        assert not [n for t in DAILY for n, _, _ in children(conn, t) if n in OWN]
    # Dropping a detached table needs ACCESS EXCLUSIVE on test_runs: never while it is read.
    assert sorted(gap(database)["shells_missed"]) == OWN
    referenced.commit()
    assert sorted(gap(database)["shells_dropped"]) == OWN
    assert state(database) == dict.fromkeys(OWN)
    assert "shells_dropped" not in gap(database)
    parents.close()
    referenced.close()


def newer_census(database, as_of):
    """A census of DAY's network and country finished just before as_of: the latest one."""
    with connect(database) as conn:
        at = as_of - timedelta(hours=2)
        batch_id = batch(conn, at)
        conn.execute(
            "INSERT INTO batch_runs(batch_id,product_id,node_id,status,started_at,finished_at) "
            "SELECT %s,product_id,node_id,'done',%s,%s FROM batch_runs LIMIT 1",
            (batch_id, at, at + timedelta(minutes=20)),
        )


async def test_an_interrupted_detach_is_finalized_and_the_export_is_unchanged(database, tmp_path):
    await census_day(database, tmp_path)
    attached, manifest = export_day(database, DAY, tmp_path / "attached")
    config, method_id = load(lenient_policy(tmp_path))
    as_of = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    newer_census(database, as_of)
    build = inputs(database, config, method_id, as_of)
    held, _ = reader(database, READ)
    with connect(database) as conn:
        conn.autocommit = True
        conn.execute("SET statement_timeout='1s'")
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn.execute(f"ALTER TABLE run_geo_buckets DETACH PARTITION {GEO} CONCURRENTLY")
    held.rollback()
    held.close()
    assert state(database)[GEO][0] == "pending"
    # With a newer census, a build's inputs are the same in full while DAY is pending.
    assert inputs(database, config, method_id, as_of) == build
    pending, _ = export_day(database, DAY, tmp_path / "pending")
    assert file_digests(pending) == file_digests(attached)
    purged = purge_day(database, DAY, manifest, LATER)
    assert purged["finalized"] == [GEO]
    assert sorted(purged["detached"]) == [name for name in OWN if name != GEO]
    assert state(database) == {name: ("detached", 0) for name in OWN}


async def test_a_run_stopped_after_the_detach_is_completed_by_the_next(database, tmp_path):
    key = await census_day(database, tmp_path)
    # Oldest first, as the job: DAY's batch retries the day before's, whose purge unlinks it.
    _, before = export_day(database, DAY - timedelta(days=1), tmp_path / "before")
    purge_day(database, DAY - timedelta(days=1), before, LATER)
    attached, manifest = export_day(database, DAY, tmp_path / "attached")
    with fake_bucket(tmp_path) as (bucket, settings):
        spaces = Spaces.from_file(settings)
        store(spaces, attached, manifest)
        with connect(database) as holder:  # an import's lock held over the purge's timeout
            holder.execute("SELECT pg_advisory_xact_lock(%s)", (INGEST_LOCK,))
            with pytest.raises(psycopg.errors.LockNotAvailable):
                purge_day(database, DAY, manifest, LATER, lock_timeout="1s")
        full = state(database)
        assert all(kind == "detached" and rows for kind, rows in full.values())
        # A detached table holding rows is never dropped in the gap.
        assert sorted(gap(database)["shells_kept"]) == OWN
        # The next export reads the detached rows: the same bytes, so the same facts.
        again, _ = export_day(database, DAY, tmp_path / "detached")
        assert file_digests(again) == file_digests(attached)
        assert run_due(database, spaces, tmp_path / "work", LATER)["archived"] == ["2026-10-01"]
    assert state(database) == {name: ("detached", 0) for name in OWN}
    with connect(database) as conn:
        assert not conn.execute("SELECT 1 FROM test_runs WHERE run_key=%s", (key,)).fetchone()


async def test_changed_counts_delete_nothing_and_keep_the_detached_rows(database, tmp_path):
    key = await census_day(database, tmp_path)
    _, manifest = export_day(database, DAY, tmp_path / "out")
    with connect(database) as conn:
        conn.execute("DELETE FROM calculation_roles WHERE run_key=%s", (key,))
    with pytest.raises(ArchiveError, match="changed since it was archived"):
        purge_day(database, DAY, manifest, LATER)
    assert all(kind == "detached" and rows for kind, rows in state(database).values())
    with connect(database) as conn:
        assert conn.execute("SELECT 1 FROM test_runs WHERE run_key=%s", (key,)).fetchone()


async def test_no_shell_is_dropped_while_a_calculation_runs(database, tmp_path):
    await census_day(database, tmp_path)
    _, manifest = export_day(database, DAY, tmp_path / "out")
    purge_day(database, DAY, manifest, LATER)
    with connect(database) as calculation:
        calculation.execute("SELECT pg_advisory_lock(%s)", (CALCULATION_KEY,))
        assert "shells_dropped" not in gap(database)
        calculation.execute("SELECT pg_advisory_unlock(%s)", (CALCULATION_KEY,))
    assert sorted(gap(database)["shells_dropped"]) == OWN


async def test_a_stopped_empty_partition_detach_leaves_the_day_purged(
    database, tmp_path, monkeypatch
):
    key = await census_day(database, tmp_path)
    empty_day = datetime(2026, 9, 28, tzinfo=UTC)
    with connect(database) as conn:
        partition(conn, "run_buckets", empty_day)
        other = conn.execute("SELECT run_key FROM test_runs WHERE batch_id IS NULL").fetchone()[0]
    empty = f"run_buckets_{empty_day:%Y_%m_%d}"
    _, manifest = export_day(database, DAY, tmp_path / "out")
    real, plans = detach.detach, []

    def stopped(database, plan, until):  # step 5's detach times out
        plans.append(plan)
        if len(plans) == 2:
            raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
        return real(database, plan, until)

    monkeypatch.setattr(detach, "detach", stopped)
    purged = purge_day(database, DAY, manifest, LATER)
    assert purged["dropped_partitions"] == [] and sorted(purged["detached"]) == OWN
    assert empty in plans[1]["run_buckets"]
    with connect(database) as conn:  # the day is done: a retry would find its rows gone
        assert not conn.execute("SELECT 1 FROM test_runs WHERE run_key=%s", (key,)).fetchone()

    def filled(database, plan, until):  # a row appears once it is detached (never in real life)
        names = real(database, plan, until)
        with connect(database) as conn:
            conn.execute(
                f"INSERT INTO {empty}(bucket_start,run_key,completed,successes,"
                "response_body_bytes,errors,status_codes,histogram_steps,histogram_counts) "
                "VALUES (%s,%s,0,0,0,'{}','{}','{}','{}')",
                (empty_day + timedelta(hours=1), other),
            )
        return names

    monkeypatch.setattr(detach, "detach", filled)
    with pytest.raises(ArchiveError, match="detached as empty hold rows now"):
        purge._drop_empty(database, DAY, detach.deadline())
    assert gap(database)["shells_kept"] == [empty]


async def test_a_shell_dropped_in_a_build_gap_before_the_check_leaves_the_job_successful(
    database, tmp_path, monkeypatch
):
    """ARCHIVE-PURGE-LOCK-2: drop_shells runs between step 5's detach and its rows check."""
    key = await census_day(database, tmp_path)
    empty_day = datetime(2026, 9, 28, tzinfo=UTC)
    with connect(database) as conn:
        partition(conn, "run_buckets", empty_day)
    empty = f"run_buckets_{empty_day:%Y_%m_%d}"
    _, manifest = export_day(database, DAY, tmp_path / "out")
    expected = {t["name"]: t["rows"] for t in manifest["tables"] if t["role"] == "fact"}
    real, dropped = detach.detach, []

    def gap_after(database, plan, until):  # a build gap comes right after the detach
        names = real(database, plan, until)
        if empty in names:
            dropped.append(gap(database))
        return names

    monkeypatch.setattr(detach, "detach", gap_after)
    purged = purge_day(database, DAY, manifest, LATER)
    assert {*OWN, empty} <= set(dropped[0]["shells_dropped"])
    assert state(database) == dict.fromkeys(OWN)
    assert empty in purged["dropped_partitions"]
    assert all(purged["deleted"].get(name, 0) == rows for name, rows in expected.items())
    with connect(database) as conn:
        assert not conn.execute("SELECT 1 FROM test_runs WHERE run_key=%s", (key,)).fetchone()
        assert conn.execute("SELECT to_regclass(%s)", (empty,)).fetchone()[0] is None


async def test_a_pending_detach_whose_table_is_gone_is_skipped_in_the_finalize(
    database, tmp_path, monkeypatch, caplog
):
    gone = "run_buckets_2020_01_01"
    monkeypatch.setattr(
        detach, "pending", lambda conn, table, day: [gone] if table == "run_buckets" else []
    )
    with caplog.at_level("INFO"):
        assert detach.finalize(database, DAY, detach.deadline()) == []
    assert f"{gone} already dropped" in caplog.text


def test_the_purge_is_retried_after_lock_errors_only_while_time_lasts(monkeypatch):
    calls = []

    def purge(database, day, manifest, now, *, until):
        calls.append(until)
        if len(calls) < 3:
            raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
        return {"day": day.isoformat()}

    monkeypatch.setattr(job, "purge_day", purge)
    monkeypatch.setattr(job, "PAUSE_S", 0)
    later = time.monotonic() + 60
    assert job.purge_retried(None, DAY, {}, LATER, later) == {"day": "2026-10-01", "attempts": 3}
    calls.clear()
    monkeypatch.setattr(job, "PAUSE_S", 600)  # less time left than one pause: no new attempt
    with pytest.raises(ArchiveError, match="purge stopped at attempt 1 of 3: LockNotAvailable"):
        job.purge_retried(None, DAY, {}, LATER, later)
    assert len(calls) == 1

    def refused(*args, **kwargs):
        calls.append(None)
        raise ArchiveError("2026-10-01 changed since it was archived")

    calls.clear()
    monkeypatch.setattr(job, "purge_day", refused)
    monkeypatch.setattr(job, "PAUSE_S", 0)
    with pytest.raises(ArchiveError, match="changed since"):
        job.purge_retried(None, DAY, {}, LATER, later)
    assert len(calls) == 1


def test_no_detach_starts_once_the_time_is_over():
    with pytest.raises(ArchiveError, match="time for detaching partitions is over"):
        detach.finalize(None, DAY, time.monotonic())
    assert detach.detach(None, {"run_buckets": []}, time.monotonic()) == []
    assert detach.first_day("run_buckets", "run_buckets_old") is None
